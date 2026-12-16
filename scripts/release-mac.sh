#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# 出「下载即用」的 Ahoy.app（2026-12-06，docs/2026-12-06-Mac下载即用设计.md §7.1–7.3）：编 App、编 iroh 桥、
# 编 Python 运行时和启动器，拼成一个包，由内而外签名，核对，报大小。公证和 DMG 是可选步骤（要明说才做）；不上传。
#
#   bash ./scripts/release-mac.sh                       # ad-hoc 签名，构建号 = 当前提交数
#   bash ./scripts/release-mac.sh 42                    # 指定构建号
#   bash ./scripts/release-mac.sh --sign "Developer ID Application: …"   # 用真身份签（要联网拿时间戳）
#   bash ./scripts/release-mac.sh --dry-run             # 只打印要做的步骤
#   bash ./scripts/release-mac.sh --allow-dirty         # 工作区有改动也照样出（默认拒绝）
#   bash ./scripts/release-mac.sh --sign "…" --notarize <钥匙串档案名>         # 再公证 Ahoy.app 并钉上票据
#   bash ./scripts/release-mac.sh --sign "…" --notarize <钥匙串档案名> --dmg   # 再出 DMG（也签名、公证、钉票据）
#   bash ./scripts/release-mac.sh --dmg                 # 只出 DMG（ad-hoc：不签 DMG、不公证，自己机器上试用）
#   bash ./scripts/release-mac.sh 42 --sign "…" --notarize <档案名> --dmg-only  # 不重编：拿产物目录里现成的 Ahoy.app 只做 DMG 那一步
#   bash ./scripts/release-mac.sh --sign "…" --notarize <档案名> --dmg --appcast \
#        --update-feed https://github.com/MIUNOo/ahoy/releases/latest/download/appcast.xml --update-key <公钥>
#                                                       # 官方包：带自动更新，并出这一版的 appcast.xml
#
# 自动更新（Sparkle 2，2026-12-07）：
# --update-feed <地址> / --update-key <公钥>：写进 Info.plist 的 SUFeedURL / SUPublicEDKey（构建设置
#   AHOY_UPDATE_FEED_URL / AHOY_UPDATE_PUBLIC_KEY）。也可以用同名的环境变量，或者写在 Configs/Local.xcconfig 里
#   （命令行 > 环境变量 > xcconfig）。两个都不给 = 这个包不查更新、菜单里没有「检查更新…」（自己出的包就该这样，
#   规则见 Sources/Shared/Protocol/UpdaterGate.swift）；只给一个会被拒绝。
#   公钥是 Sparkle 的 generate_keys 打印的那串 base64，不是秘密。私钥留在登录钥匙串里，这个脚本从不读它、不打印它。
# --appcast：DMG 公证、钉好票据之后，出这一版的 appcast.xml（要同时给 --dmg 和 --notarize）。
#   让 Sparkle 下载的就是那个 DMG（Sparkle 推荐的分发格式：APFS + lzfse，已签名公证；下载页和更新用同一个文件）。
#   签名用 Sparkle 自带的 sign_update：它自己从登录钥匙串取私钥（第一次会弹框问能不能访问钥匙串）。
#   出包前先拿一个小文件试签一次，并用包里的 SUPublicEDKey 验一遍——钥匙串里没有密钥、或者和包里的公钥
#   不是一对，马上停，不白等公证。appcast 里是：构建号（sparkle:version）、版本号、最低系统版本、
#   DMG 的地址 / 长度 / EdDSA 签名。做完把 DMG 和 appcast.xml 一起传到 GitHub Release v<版本>。
# --download-url-base <地址>：DMG 的下载地址 = <地址>/v<版本>/Ahoy-<版本>.dmg。不给时从更新地址推：
#   https://github.com/<owner>/<repo>/releases/latest/download/appcast.xml → https://github.com/<owner>/<repo>/releases/download
#   更新地址不是这个形状就必须明给。
# SPARKLE_BIN（环境变量）：sign_update 所在的目录。默认是这次编 App 时 SwiftPM 解出来的那份
#   （产物目录/DerivedData/SourcePackages/artifacts/sparkle/Sparkle/bin），和包里的 Sparkle 是同一版。
#
# --notarize <档案名>：档案是 `xcrun notarytool store-credentials <档案名>` 存进钥匙串的那个；必须同时给真的 --sign
#   身份（ad-hoc 签的包公证不了，直接拒绝）。动手之前先试一次档案能不能读（notarytool history），读不了马上停：
#   这个档案出现过时好时坏（「No Keychain password item found for profile」），多半是登录钥匙串被锁了。
#   提交的是 ditto 压的 Ahoy.zip，等结果（--wait）；不是 Accepted 就停，报提交号和取日志的命令。
#   通过后 stapler staple + validate，再重压一份 Ahoy.zip（里面是钉好票据的包）。
# --dmg：出 Ahoy-<版本>.dmg（Ahoy.app + /Applications 的替身，APFS、ULFO）。真身份时给 DMG 签名（--timestamp）；
#   同时给了 --notarize 就把 DMG 也公证、钉票据，再用 spctl 按「打开」核一遍。最后报大小和 SHA-256。
#   提交 DMG 之前会再试一次档案；这时读不了，已经钉好票据的 Ahoy.app 原样留着，按提示用 --dmg-only 只重跑这一步。
# --dmg-only：跳过第 1–8 步，用产物目录里现成的 Ahoy.app 做 DMG（隐含 --dmg）。构建号要和那次出包的一样
#   （默认是当前提交数，中间有新提交就得明写）；不检查工作区（这一步不编任何东西）。
#
# 产物在 build/mac-release/<版本>-<构建号>/（build/ 已在 .gitignore 里）：
#   Ahoy.app        拼好、签好的包（公证过的话已钉票据）
#   Ahoy.zip        ditto 压的（没公证时只为报压缩后多大，别拿去分发；公证过的话里面是钉好票据的包）
#   Ahoy-<版本>.dmg  给了 --dmg 才有
#   appcast.xml     给了 --appcast 才有
#   DerivedData/、iroh-build/、runtime/   中间产物，留着下次增量编（DerivedData 里编出来的 Ahoy.app 拼完就删，见第 4 步）
#   *.log
#
# 包里的布局（为什么这样放见 docs 那篇 §7.2，和下面 assemble 那段的注释）：
#   Contents/MacOS/Ahoy                                  App 本身（xcodebuild Release）
#   Contents/Helpers/Ahoy Services                       启动器：进程里嵌 CPython，跑网关 / 任务服务
#   Contents/Helpers/speech2agent-iroh                   iroh 桥（apps/IrohBridge）
#   Contents/Frameworks/libpython3.12.dylib              启动器经 rpath 链接
#   Contents/Frameworks/Sparkle.framework                自动更新（xcodebuild 嵌进来的；XPC 服务删掉，见第 4 步）
#   Contents/Resources/ahoy-runtime/ahoy-runtime.json    运行时清单（App 靠它判定「打包模式」，ServiceModeChoice）
#   Contents/Resources/ahoy-runtime/python/lib/…         标准库 + site-packages（含 .so）
#   Contents/Resources/{LICENSE,THIRD_PARTY_NOTICES.md}  本项目的许可证、第三方组件的声明（仓库根那两份，原样拷）
#   Contents/Library/LaunchAgents/com.speech2agent.app.{wsgateway,taskserver,irohbridge}.plist
#
# 签名：默认 ad-hoc（-，不要任何 Apple 账号），此时不带时间戳，启动器多带 disable-library-validation
# （ad-hoc 没有 Team ID，库校验过不去；见 apps/AhoyServices/AhoyServices-adhoc.entitlements）。
# 给了真身份就带 --timestamp，启动器的 entitlements 是空的。每个可执行文件的 entitlements 都是仓库里的文件：
#   App                apps/Speech2Agent/Configs/AhoyMac.entitlements（麦克风）/ AhoyMac-adhoc.entitlements
#                      （ad-hoc 时多一条 disable-library-validation：不然加载不了 ad-hoc 的 Sparkle.framework）
#   Sparkle            Autoupdate、Updater.app、框架本身：不带 entitlements（照 Sparkle 文档的顺序和写法）
#   Ahoy Services      apps/AhoyServices/AhoyServices.entitlements（空）/ AhoyServices-adhoc.entitlements
#   speech2agent-iroh  apps/IrohBridge/speech2agent-iroh.entitlements（空）
# 身份字符串里有 Team ID，脚本不打印它。
#
# 前提：Apple 芯片的 Mac（运行时只有 arm64）、Xcode、uv（brew install uv）、能上网（第一次要下 Python、wheel、iroh-ffi）。
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP_DIR="$REPO_ROOT/apps/Speech2Agent"
PROJECT="$APP_DIR/Speech2Agent.xcodeproj"
SCHEME="Speech2Agent"
CONFIGURATION="Release"
IROH_DIR="$REPO_ROOT/apps/IrohBridge"
AGENTS_SRC="$APP_DIR/Configs/LaunchAgents"
APP_ENTITLEMENTS="$APP_DIR/Configs/AhoyMac.entitlements"
APP_ENTITLEMENTS_ADHOC="$APP_DIR/Configs/AhoyMac-adhoc.entitlements"
IROH_ENTITLEMENTS="$IROH_DIR/speech2agent-iroh.entitlements"
# 随包带的许可证文件（仓库根 → Contents/Resources/）：包里有别人的代码，许可证要求把声明一起发出去。
LEGAL_FILES=("$REPO_ROOT/LICENSE" "$REPO_ROOT/THIRD_PARTY_NOTICES.md")

if [[ -z "${DEVELOPER_DIR:-}" && -d /Applications/Xcode.app/Contents/Developer ]]; then
    export DEVELOPER_DIR=/Applications/Xcode.app/Contents/Developer
fi

usage() {
    # 头部注释从第 3 行到 set -euo pipefail 之前
    awk 'NR >= 3 && /^set -euo pipefail/ { exit } NR >= 3 { sub(/^# ?/, ""); print }' "${BASH_SOURCE[0]}"
}

DRY_RUN=0
ALLOW_DIRTY=0
BUILD_NUMBER=""
SIGN_ID="-"
NOTARY_PROFILE=""
MAKE_DMG=0
DMG_ONLY=0
MAKE_APPCAST=0
UPDATE_FEED="${AHOY_UPDATE_FEED_URL:-}"
UPDATE_KEY="${AHOY_UPDATE_PUBLIC_KEY:-}"
DOWNLOAD_BASE=""
while [[ $# -gt 0 ]]; do
    case "$1" in
        --dry-run) DRY_RUN=1 ;;
        --allow-dirty) ALLOW_DIRTY=1 ;;
        --sign) SIGN_ID="${2:?--sign 后面要跟签名身份（ad-hoc 用 -）}"; shift ;;
        --notarize) NOTARY_PROFILE="${2:?--notarize 后面要跟钥匙串档案名（xcrun notarytool store-credentials 存的那个）}"; shift ;;
        --dmg) MAKE_DMG=1 ;;
        --dmg-only) MAKE_DMG=1; DMG_ONLY=1 ;;
        --appcast) MAKE_APPCAST=1 ;;
        --update-feed) UPDATE_FEED="${2:?--update-feed 后面要跟 appcast 的地址（https://…/appcast.xml）}"; shift ;;
        --update-key) UPDATE_KEY="${2:?--update-key 后面要跟 EdDSA 公钥（Sparkle 的 generate_keys 打印的那串）}"; shift ;;
        --download-url-base) DOWNLOAD_BASE="${2:?--download-url-base 后面要跟地址（DMG 在 <地址>/v<版本>/ 下）}"; shift ;;
        -h|--help) usage; exit 0 ;;
        -*) echo "不认识的参数：$1" >&2; usage >&2; exit 2 ;;
        *)
            if [[ -n "$BUILD_NUMBER" ]]; then echo "构建号只能给一个" >&2; exit 2; fi
            BUILD_NUMBER="$1"
            ;;
    esac
    shift
done

cd "$REPO_ROOT"

# ad-hoc 签的包没有 Developer ID，公证一定被拒；别白等几分钟，直接说。
if [[ -n "$NOTARY_PROFILE" && "$SIGN_ID" == "-" ]]; then
    echo "--notarize 要配真的签名身份：加 --sign \"Developer ID Application: …\"（ad-hoc 签的包公证不了）" >&2
    exit 2
fi
if [[ "$NOTARY_PROFILE" == -* ]]; then
    echo "--notarize 后面要跟钥匙串档案名，收到的是：$NOTARY_PROFILE" >&2
    exit 2
fi

# ── 自动更新的参数，能在动手前查的先查。
if [[ -n "$UPDATE_FEED" && -z "$UPDATE_KEY" || -z "$UPDATE_FEED" && -n "$UPDATE_KEY" ]]; then
    echo "更新地址（--update-feed）和公钥（--update-key）要么都给、要么都不给：只有一样的包查不了更新。" >&2
    exit 2
fi
if [[ -n "$UPDATE_FEED" && "$UPDATE_FEED" != https://?* ]]; then
    echo "--update-feed 要是 https 地址，收到的是：$UPDATE_FEED" >&2
    exit 2
fi
if [[ -n "$UPDATE_KEY" ]] && ! [[ "$UPDATE_KEY" =~ ^[A-Za-z0-9+/]{43}=$ ]]; then
    echo "--update-key 不像 EdDSA 公钥（应该是 44 个字符的 base64，generate_keys 打印的那串）" >&2
    exit 2
fi
if [[ -n "$DOWNLOAD_BASE" && "$DOWNLOAD_BASE" != https://?* ]]; then
    echo "--download-url-base 要是 https 地址，收到的是：$DOWNLOAD_BASE" >&2
    exit 2
fi
DOWNLOAD_BASE="${DOWNLOAD_BASE%/}"
if [[ $MAKE_APPCAST -eq 1 && ( $MAKE_DMG -eq 0 || -z "$NOTARY_PROFILE" ) ]]; then
    echo "--appcast 要同时给 --dmg 和 --notarize：appcast 指向的是公证过、钉好票据的 DMG。" >&2
    exit 2
fi

if [[ "$SIGN_ID" == "-" ]]; then
    SIGN_NOTE="ad-hoc（-）"
    TS_FLAG="--timestamp=none"
    # ad-hoc 没有 Team ID：App 要多带 disable-library-validation 才加载得了 ad-hoc 的 Sparkle.framework
    APP_ENTITLEMENTS="$APP_ENTITLEMENTS_ADHOC"
else
    SIGN_NOTE="给定的身份（不打印：里面有 Team ID）"
    TS_FLAG="--timestamp"
fi

# ── 构建号：默认提交数，单调递增（和 release-ios.sh 一样）。
# 它就是 CFBundleVersion，自动更新（Sparkle）**只比它**来判断哪个新：发出去的包构建号必须一版比一版大。
# 提交数只在同一条线性历史上才单调——浅克隆数出来的是错的（直接拒绝）；从别的分支出包、改写过历史之后，
# 自己看一眼它比上一版大，不然明写一个。
if [[ -z "$BUILD_NUMBER" ]]; then
    if [[ "$(git rev-parse --is-shallow-repository)" == true ]]; then
        echo "这是浅克隆，提交数不是真的，拿它当构建号会比已发布的小（自动更新只比构建号）。先 git fetch --unshallow，或者明写构建号。" >&2
        exit 2
    fi
    BUILD_NUMBER="$(git rev-list --count HEAD)"
fi
if ! [[ "$BUILD_NUMBER" =~ ^[0-9]+$ ]]; then
    echo "构建号要是整数（比如 42），收到的是：$BUILD_NUMBER" >&2
    exit 2
fi
GIT_SHA="$(git rev-parse HEAD)"

# ── 工作区要干净：包里是什么，得能从某个提交原样复现（build-python-bundle.sh 编的是工作区里的 Python 包）。
# 已跟踪文件的改动全算；未跟踪文件只算会进包的目录里的。
dirty="$(git status --porcelain --untracked-files=no
         git status --porcelain --untracked-files=all -- "$APP_DIR" "$IROH_DIR" apps/AhoyServices \
             voice_gateway task_server | grep '^??' || true)"
if [[ -n "$dirty" && $DMG_ONLY -eq 0 ]]; then
    if [[ $ALLOW_DIRTY -eq 1 ]]; then
        echo "警告：工作区有改动，按 --allow-dirty 继续。" >&2
    elif [[ $DRY_RUN -eq 1 ]]; then
        echo "警告：工作区有改动；真跑时会拒绝（除非加 --allow-dirty）。" >&2
    else
        echo "工作区有改动，拒绝出包（要出就加 --allow-dirty）：" >&2
        echo "$dirty" >&2
        exit 1
    fi
fi

# ── 版本号：唯一来源是 VERSION，先确认各处一致。
if ! bash "$REPO_ROOT/scripts/check-version.sh" >/dev/null; then
    bash "$REPO_ROOT/scripts/check-version.sh" >&2 || true
    exit 1
fi
VERSION="$(tr -d '[:space:]' < "$REPO_ROOT/VERSION")"

OUT_DIR="$REPO_ROOT/build/mac-release/${VERSION}-${BUILD_NUMBER}"
DERIVED="$OUT_DIR/DerivedData"
IROH_BUILD="$OUT_DIR/iroh-build"
RUNTIME_OUT="$OUT_DIR/runtime"
APP="$OUT_DIR/Ahoy.app"
ZIP="$OUT_DIR/Ahoy.zip"
DMG="$OUT_DIR/Ahoy-${VERSION}.dmg"
DMG_STAGE="$OUT_DIR/dmg-staging.noindex"
APPCAST="$OUT_DIR/appcast.xml"
SPARKLE_FW_REL="Contents/Frameworks/Sparkle.framework"
# Sparkle 的工具（sign_update）：默认用这次编 App 时 SwiftPM 解出来的那份，和包里的框架同一版。
SPARKLE_BIN="${SPARKLE_BIN:-$DERIVED/SourcePackages/artifacts/sparkle/Sparkle/bin}"
BUILT_APP="$DERIVED/Build/Products/$CONFIGURATION/Ahoy.app"
MANIFEST_REL="Resources/ahoy-runtime/ahoy-runtime.json"

# ── 包里不带这台机器的路径（用户名、目录结构）。路径有三条路进二进制，各堵各的：
# 1. 源文件路径的字面量（Swift 的 #file / #filePath，C 的 __FILE__）和调试信息里的路径：编译时用
#    -file-prefix-map / -ffile-prefix-map 把仓库根换成「.」。DerivedData、iroh 的 scratch 目录都在仓库里
#    （build/mac-release/…），一并盖住。仓库根有两种写法都要换：APFS 不分大小写，脚本拿到的是你 cd 时
#    敲的那个（…/projects/…），Xcode 给编译器的是盘上真正的大小写（…/Projects/…）。/bin/pwd -P 给后一种
#    （bash 内建的 pwd -P 不行：目录没变它就照抄 $PWD）。
# 2. 链接器留在二进制里的调试表（每个 .o / .a 的绝对路径，dsymutil 靠它出 .dSYM）：Release 默认只在
#    归档（install）时才 strip，这里是 build，所以带 DEPLOYMENT_POSTPROCESSING=YES 让 Xcode 在出完 .dSYM
#    之后照样 strip（STRIP_INSTALLED_PRODUCT 本来就是 YES）。iroh 桥是 swift build 编的，没有这一步，
#    拷进包之后自己 strip -S（第 4 步）。
# 3. .pyc：build-python-bundle.sh 用 compileall -s/-p 编，见那边第 4 步。
# 这些只在出包时带（命令行上的构建设置），平时在 Xcode 里编、跑单测都不受影响——单测靠 #filePath 找仓库里的文件。
# 第 5 步之后 check-no-build-paths.sh 把拼好的包整个扫一遍，还有就不签名。
REPO_REAL="$(/bin/pwd -P)"
PREFIX_ROOTS=("$REPO_ROOT")
[[ "$REPO_REAL" != "$REPO_ROOT" ]] && PREFIX_ROOTS+=("$REPO_REAL")
swift_prefix_flags=""   # 给 xcodebuild 的 OTHER_SWIFT_FLAGS（一个字符串，Xcode 自己按引号拆）
c_prefix_flags=""       # 给 xcodebuild 的 OTHER_CFLAGS
iroh_prefix_args=()     # 给 swift build 的
for root in "${PREFIX_ROOTS[@]}"; do
    [[ "$root" != *[\"\\]* ]] || { echo "仓库路径里有引号或反斜杠，没法安全地传给编译器：$root" >&2; exit 1; }
    swift_prefix_flags+=" -file-prefix-map \"$root=.\""
    c_prefix_flags+=" \"-ffile-prefix-map=$root=.\""
    iroh_prefix_args+=(-Xswiftc -file-prefix-map -Xswiftc "$root=." -Xcc "-ffile-prefix-map=$root=.")
done

xcode_cmd=(xcodebuild build
    -project "$PROJECT" -scheme "$SCHEME" -configuration "$CONFIGURATION"
    -destination 'generic/platform=macOS'
    -derivedDataPath "$DERIVED"
    "ARCHS=arm64" "ONLY_ACTIVE_ARCH=NO"
    "CURRENT_PROJECT_VERSION=$BUILD_NUMBER"
    "CODE_SIGN_IDENTITY=-"
    # \$(inherited)：工程和 SwiftPM 包自己设的旗标照旧，只在后面追加
    "OTHER_SWIFT_FLAGS=\$(inherited)$swift_prefix_flags"
    "OTHER_CFLAGS=\$(inherited)$c_prefix_flags"
    "DEPLOYMENT_POSTPROCESSING=YES")
# 自动更新的地址和公钥：给了才传（命令行的构建设置盖得住 xcconfig）；没给就用 xcconfig 里的（默认空）。
if [[ -n "$UPDATE_FEED" ]]; then
    xcode_cmd+=("AHOY_UPDATE_FEED_URL=$UPDATE_FEED" "AHOY_UPDATE_PUBLIC_KEY=$UPDATE_KEY")
fi
iroh_cmd=(swift build -c release --arch arm64 --package-path "$IROH_DIR" --scratch-path "$IROH_BUILD"
    "${iroh_prefix_args[@]}")
runtime_cmd=(bash "$REPO_ROOT/scripts/build-python-bundle.sh" "$RUNTIME_OUT"
    --sign "$SIGN_ID" --version "$VERSION" --build "$BUILD_NUMBER")

print_cmd() { printf '  '; printf '%q ' "$@"; printf '\n'; }
# download_base_from_feed <更新地址>：GitHub Release 的「latest/download」地址 → 同一个仓库的 releases/download；
# 不是这个形状就打印空。
download_base_from_feed() {
    if [[ "$1" =~ ^(https://github\.com/[^/]+/[^/]+/releases)/latest/download/[^/]+$ ]]; then
        printf '%s/download\n' "${BASH_REMATCH[1]}"
    fi
}
# 打印签名命令时把身份换成占位（身份里有 Team ID）
print_sign_cmd() { local a=() x; for x in "$@"; do [[ "$x" == "$SIGN_ID" && "$SIGN_ID" != "-" ]] && x="<identity>"; a+=("$x"); done; print_cmd "${a[@]}"; }

echo "Ahoy.app ${VERSION}（构建号 ${BUILD_NUMBER}，${GIT_SHA:0:12}），签名：${SIGN_NOTE}。"
echo "产物目录：$OUT_DIR"

# 重跑「只做 DMG」那一步的命令（身份不打印：里面有 Team ID）。
rerun_dmg_cmd() {
    local s="bash ./scripts/release-mac.sh $BUILD_NUMBER --dmg-only"
    [[ "$SIGN_ID" != "-" ]] && s+=' --sign "<同一个签名身份>"'
    [[ -n "$NOTARY_PROFILE" ]] && s+=" --notarize $(printf '%q' "$NOTARY_PROFILE")"
    [[ $MAKE_APPCAST -eq 1 ]] && s+=" --appcast"
    [[ $MAKE_APPCAST -eq 1 && -n "$DOWNLOAD_BASE" ]] && s+=" --download-url-base $(printf '%q' "$DOWNLOAD_BASE")"
    printf '%s\n' "$s"
}

# dry-run 里公证 / DMG 两步要打印的东西（整套出包和 --dmg-only 共用）。
dry_run_notarize_app() {
    echo "[dry-run] 9. 公证 Ahoy.app（钥匙串档案 ${NOTARY_PROFILE}）：先试档案能不能读，读不了马上停："
    print_cmd xcrun notarytool history --keychain-profile "$NOTARY_PROFILE"
    print_cmd xcrun notarytool submit "$ZIP" --keychain-profile "$NOTARY_PROFILE" --wait --output-format json
    echo "    （不是 Accepted 就停：报提交号，和 xcrun notarytool log <提交号> --keychain-profile ${NOTARY_PROFILE}）"
    print_cmd xcrun stapler staple "$APP"
    print_cmd xcrun stapler validate "$APP"
    print_cmd spctl -a -t exec -vv "$APP"
    echo "    再重压一份 ${ZIP}（里面是钉好票据的包）"
}
dry_run_dmg() {
    echo "[dry-run] 10. 出 DMG：ditto $APP → $DMG_STAGE/Ahoy.app，加 /Applications 的替身，然后："
    print_cmd hdiutil create -volname Ahoy -fs APFS -format ULFO -srcfolder "$DMG_STAGE" -ov "$DMG"
    if [[ "$SIGN_ID" != "-" ]]; then
        print_sign_cmd codesign --force --sign "$SIGN_ID" --timestamp "$DMG"
    else
        echo "    （ad-hoc：不给 DMG 签名）"
    fi
    if [[ -n "$NOTARY_PROFILE" ]]; then
        echo "    公证 DMG（提交前再试一次档案；读不了就留着已钉票据的 Ahoy.app，提示重跑：$(rerun_dmg_cmd)）："
        print_cmd xcrun notarytool history --keychain-profile "$NOTARY_PROFILE"
        print_cmd xcrun notarytool submit "$DMG" --keychain-profile "$NOTARY_PROFILE" --wait --output-format json
        print_cmd xcrun stapler staple "$DMG"
        print_cmd xcrun stapler validate "$DMG"
        print_cmd spctl -a -vv -t open --context context:primary-signature "$DMG"
    fi
    echo "    报 DMG 的大小和 SHA-256"
}
dry_run_appcast() {
    echo "[dry-run] 11. 出 appcast.xml（让 Sparkle 下载的是上一步那个公证过的 DMG）："
    echo "    先查：包里的 SUFeedURL / SUPublicEDKey 都有；sign_update 找得到；拿一个小文件试签并用 SUPublicEDKey 验"
    echo "    （这一查在编完 App 之后马上做：钥匙串里没有密钥、或者和包里的公钥不是一对，就不往下白等公证）"
    echo "    签 DMG（私钥由 sign_update 自己从登录钥匙串读，脚本不碰也不打印）："
    print_cmd "$SPARKLE_BIN/sign_update" -p "$DMG"
    echo "    用包里的 SUPublicEDKey 验这个签名，然后写 ${APPCAST}："
    echo "      sparkle:version = ${BUILD_NUMBER}，sparkle:shortVersionString = ${VERSION}，sparkle:minimumSystemVersion = 包里的 LSMinimumSystemVersion"
    echo "      enclosure url = $(dry_run_download_base)/v${VERSION}/$(basename "$DMG")"
    print_cmd xmllint --noout "$APPCAST"
    echo "    最后提示：把 $(basename "$DMG") 和 appcast.xml 一起传到 GitHub Release v${VERSION}"
}
# dry-run 时还没有编出来的包：下载地址只能从命令行 / 环境变量给的更新地址推。
dry_run_download_base() {
    local base="$DOWNLOAD_BASE"
    [[ -z "$base" && -n "$UPDATE_FEED" ]] && base="$(download_base_from_feed "$UPDATE_FEED")"
    printf '%s\n' "${base:-<从包里的 SUFeedURL 推，推不出就要 --download-url-base>}"
}

if [[ $DRY_RUN -eq 1 && $DMG_ONLY -eq 1 ]]; then
    echo
    echo "[dry-run] --dmg-only：跳过第 1–8 步，用现成的 ${APP}（先核对签名；要公证的话它得已经钉了票据）"
    dry_run_dmg
    [[ $MAKE_APPCAST -eq 1 ]] && dry_run_appcast
    exit 0
fi

if [[ $DRY_RUN -eq 1 ]]; then
    echo
    echo "[dry-run] 1. 编 App（Release，arm64，hardened runtime；先 ad-hoc，第 6 步重签）："
    print_cmd "${xcode_cmd[@]}"
    if [[ -n "$UPDATE_FEED" ]]; then
        echo "    自动更新：开（SUFeedURL = ${UPDATE_FEED}，SUPublicEDKey 已给）"
    else
        echo "    自动更新：命令行 / 环境变量没给更新地址和公钥——除非 Local.xcconfig 里写了，这个包不查更新"
    fi
    echo "[dry-run] 2. 编 iroh 桥（单独的 scratch 目录，不碰 apps/IrohBridge/.build）："
    print_cmd "${iroh_cmd[@]}"
    echo "[dry-run] 3. 编 Python 运行时 + 启动器 Ahoy Services，并签名（${SIGN_NOTE}）、自检："
    print_sign_cmd "${runtime_cmd[@]}"
    echo "[dry-run] 4. 拼装：ditto $BUILT_APP → ${APP}；并入 runtime/Contents（Helpers、Frameworks、Resources/ahoy-runtime）；"
    echo "          iroh 桥 → Contents/Helpers/speech2agent-iroh；$AGENTS_SRC/*.plist → Contents/Library/LaunchAgents/"
    echo "          删掉 Sparkle.framework 里的 XPCServices（Installer.xpc / Downloader.xpc 只有沙盒 App 才用）"
    echo "          LICENSE、THIRD_PARTY_NOTICES.md → Contents/Resources/"
    echo "          iroh 桥拷进包之后 strip -S（去掉链接器留的调试表：里面是每个 .o 的绝对路径）"
    echo "          拼完删掉 $DERIVED 里编出来的 Ahoy.app（同一个 bundle id 不留第二份能启动的；.dSYM 留着）"
    echo "[dry-run] 5. 写运行时清单 Contents/${MANIFEST_REL}（版本、构建号、Python 版本、布局、入口）"
    echo "          然后把整个包扫一遍，里面还有这台机器的路径（/Users/<用户名>/…）就停，不签名："
    print_cmd bash "$REPO_ROOT/scripts/check-no-build-paths.sh" "$APP"
    echo "[dry-run] 6. 由内而外签名（--options runtime ${TS_FLAG}）："
    print_sign_cmd codesign --force --sign "$SIGN_ID" --options runtime "$TS_FLAG" --identifier com.speech2agent.irohbridge \
        --entitlements "$IROH_ENTITLEMENTS" "$APP/Contents/Helpers/speech2agent-iroh"
    echo "    （运行时的 .so / libpython / 启动器在第 3 步已签）"
    echo "    Sparkle（照它文档的顺序：Autoupdate → Updater.app → 框架；不用 --deep）："
    print_sign_cmd codesign --force --sign "$SIGN_ID" --options runtime "$TS_FLAG" "$APP/$SPARKLE_FW_REL/Versions/B/Autoupdate"
    print_sign_cmd codesign --force --sign "$SIGN_ID" --options runtime "$TS_FLAG" "$APP/$SPARKLE_FW_REL/Versions/B/Updater.app"
    print_sign_cmd codesign --force --sign "$SIGN_ID" --options runtime "$TS_FLAG" "$APP/$SPARKLE_FW_REL"
    print_sign_cmd codesign --force --sign "$SIGN_ID" --options runtime "$TS_FLAG" --entitlements "$APP_ENTITLEMENTS" "$APP"
    echo "[dry-run] 7. 核对：codesign --verify --deep --strict；每个可执行文件的 entitlements；check-version.sh 带清单；"
    echo "          Info.plist 的版本 / 构建号、自动更新那几个键（地址和公钥成对、不静默安装）；"
    echo "          在包里跑一遍 Ahoy Services selfcheck（hardened runtime 下）、speech2agent-iroh version；包里没被写过"
    echo "[dry-run] 8. 报大小：du、ditto -c -k 压一份 $ZIP"
    [[ -n "$NOTARY_PROFILE" ]] && dry_run_notarize_app
    [[ $MAKE_DMG -eq 1 ]] && dry_run_dmg
    [[ $MAKE_APPCAST -eq 1 ]] && dry_run_appcast
    exit 0
fi

[[ "$(uname -s)" == Darwin && "$(uname -m)" == arm64 ]] || { echo "要在 Apple 芯片的 Mac 上出包（运行时只有 arm64）" >&2; exit 1; }
for f in "$APP_ENTITLEMENTS" "$IROH_ENTITLEMENTS" "$AGENTS_SRC"/*.plist "${LEGAL_FILES[@]}"; do
    [[ -f "$f" ]] || { echo "缺 $f" >&2; exit 1; }
done
mkdir -p "$OUT_DIR"
T0=$SECONDS

# run <日志名> <命令…>：日志进文件，失败时把尾巴打出来。
run() {
    local log="$OUT_DIR/$1.log"; shift
    if ! "$@" >"$log" 2>&1; then
        tail -n 40 "$log" >&2
        echo "失败，完整日志：$log" >&2
        exit 1
    fi
}

size() { du -sh "$1" | cut -f1 | tr -d ' '; }

# ── 公证（可选）。档案名不是秘密，凭据本身在钥匙串里，脚本碰不到也不打印。
# 档案能不能读：拿一条只读命令试，输出全丢掉（里面是历史提交记录），只看退出码。
notary_profile_ok() { xcrun notarytool history --keychain-profile "$NOTARY_PROFILE" >/dev/null 2>&1; }
notary_profile_hint() {
    cat >&2 <<EOF
读不了公证用的钥匙串档案「${NOTARY_PROFILE}」（xcrun notarytool history 失败）。
这个档案出现过时好时坏（No Keychain password item found for profile），多半是登录钥匙串被锁了，也可能是没网。先试：
  security unlock-keychain ~/Library/Keychains/login.keychain-db
还不行就重存一次档案：
  xcrun notarytool store-credentials $(printf '%q' "$NOTARY_PROFILE")
EOF
}

# notarize_file <文件> <日志标签>：提交、等结果。只有 Accepted 返回 0；其余把提交号和取日志的命令说清楚，返回 1。
notarize_file() {
    local file="$1" tag="$2" log="$OUT_DIR/notary-$2.log" parsed id status
    echo "  提交 ${file#"$OUT_DIR"/}，等公证结果（一般几分钟；日志 ${log}）"
    # 退出码不可靠（被拒时也可能是 0），一律看 JSON 里的 status
    xcrun notarytool submit "$file" --keychain-profile "$NOTARY_PROFILE" --wait --output-format json \
        >"$log" 2>"$log.err" || true
    parsed="$(/usr/bin/python3 -I -c 'import json, re, sys
t = open(sys.argv[1], encoding="utf-8", errors="replace").read()
m = re.search(r"\{.*\}", t, re.S)
try:
    d = json.loads(m.group(0)) if m else {}
except ValueError:
    d = {}
print(d.get("id") or "-", str(d.get("status") or "-").replace(" ", "_"))' "$log")"
    id="${parsed%% *}"; status="${parsed#* }"
    if [[ "$status" == "Accepted" ]]; then
        echo "  公证通过（提交号 ${id}）"
        return 0
    fi
    echo "公证没通过：${file#"$OUT_DIR"/} 的结果是 ${status}（要的是 Accepted）。" >&2
    if [[ "$id" != "-" ]]; then
        echo "提交号：$id" >&2
        echo "看苹果给的原因：xcrun notarytool log $id --keychain-profile $(printf '%q' "$NOTARY_PROFILE")" >&2
    else
        echo "没拿到提交号（多半没交上去：档案读不了 / 没网）。notarytool 的输出：" >&2
        tail -n 20 "$log.err" "$log" >&2 || true
    fi
    return 1
}

# gatekeeper_check <说明> <spctl 参数…>：要 accepted；origin 行有 Team ID，不打。
gatekeeper_check() {
    local what="$1" out rc=0; shift
    out="$(spctl "$@" 2>&1)" || rc=$?
    grep -v -i 'origin=' <<<"$out" | sed 's/^/  /' || true
    [[ $rc -eq 0 ]] || { echo "Gatekeeper 不认${what}（spctl 退出码 ${rc}）" >&2; return 1; }
}

notarize_app() {
    echo "＋ 公证 Ahoy.app"
    notary_profile_ok || { notary_profile_hint; echo "Ahoy.app 已经拼好签好（${APP}），只是还没公证；档案修好后整套重跑。" >&2; exit 1; }
    notarize_file "$ZIP" app || exit 1
    xcrun stapler staple "$APP" >"$OUT_DIR/staple-app.log" 2>&1 \
        || { tail -n 20 "$OUT_DIR/staple-app.log" >&2; echo "给 Ahoy.app 钉票据失败" >&2; exit 1; }
    xcrun stapler validate "$APP" >>"$OUT_DIR/staple-app.log" 2>&1 \
        || { tail -n 20 "$OUT_DIR/staple-app.log" >&2; echo "Ahoy.app 的票据核对失败" >&2; exit 1; }
    echo "  票据已钉上并核对（stapler validate）"
    gatekeeper_check " Ahoy.app" -a -t exec -vv "$APP" || exit 1
    # 刚才那份 zip 里是没钉票据的包；重压，免得有人拿旧的去分发
    rm -f "${ZIP:?}"
    ditto -c -k --sequesterRsrc --keepParent "$APP" "$ZIP"
    echo "  Ahoy.zip 已重压（$(size "$ZIP")，里面是钉好票据的包）"
}

# make_dmg <App> <DMG> <暂存目录>：只管把盘映像做出来、（真身份时）签上名。单独成函数是为了能拿一个假 .app 试。
make_dmg() {
    local app="$1" dmg="$2" stage="$3"
    rm -rf "${stage:?}" "${dmg:?}"
    mkdir -p "$stage" || return 1
    # 暂存目录里会短暂多出一份 Ahoy.app：目录名带 .noindex（Spotlight 不收），做完马上删（失败也删）
    # shellcheck disable=SC2064  # 就是要现在展开：退出时删的是这一次的暂存目录
    trap "rm -rf $(printf '%q' "$stage")" EXIT
    # 这个函数是在 `make_dmg … || exit 1` 里调的，set -e 在里面不生效：每一步自己接 || return 1
    ditto "$app" "$stage/$(basename "$app")" || return 1
    ln -s /Applications "$stage/Applications" || return 1
    if ! hdiutil create -volname Ahoy -fs APFS -format ULFO -srcfolder "$stage" -ov "$dmg" >"$OUT_DIR/hdiutil.log" 2>&1; then
        tail -n 20 "$OUT_DIR/hdiutil.log" >&2
        echo "hdiutil 没做出 $dmg" >&2
        return 1
    fi
    rm -rf "${stage:?}"
    trap - EXIT
    hdiutil verify "$dmg" >>"$OUT_DIR/hdiutil.log" 2>&1 || { echo "hdiutil verify 没过：$dmg" >&2; return 1; }
    if [[ "$SIGN_ID" != "-" ]]; then
        codesign --force --sign "$SIGN_ID" --timestamp "$dmg" || { echo "给 DMG 签名失败" >&2; return 1; }
        codesign --verify --strict "$dmg" || { echo "DMG 的签名核对失败" >&2; return 1; }
        echo "  DMG 已签名（带时间戳）"
    else
        echo "  ad-hoc：DMG 不签名（别人下载后 Gatekeeper 会拦；只能自己机器上试）"
    fi
}

dmg_step() {
    echo "＋ 出 DMG ${DMG#"$OUT_DIR"/}"
    make_dmg "$APP" "$DMG" "$DMG_STAGE" || exit 1
    if [[ -n "$NOTARY_PROFILE" ]]; then
        # 离上次读档案可能已经过了好几分钟，再试一次；这时读不了，前面的成果（钉好票据的 Ahoy.app）不动。
        if ! notary_profile_ok; then
            notary_profile_hint
            echo "Ahoy.app 已经公证并钉好票据，原样留在 ${APP}；DMG 做出来了但还没公证，别分发。" >&2
            echo "档案修好后只重跑 DMG 这一步（不重编、不重新公证 App）：" >&2
            echo "  $(rerun_dmg_cmd)" >&2
            exit 1
        fi
        if ! notarize_file "$DMG" dmg; then
            echo "Ahoy.app 那份公证和票据不受影响（${APP}）。问题解决后只重跑 DMG 这一步：" >&2
            echo "  $(rerun_dmg_cmd)" >&2
            exit 1
        fi
        xcrun stapler staple "$DMG" >"$OUT_DIR/staple-dmg.log" 2>&1 \
            || { tail -n 20 "$OUT_DIR/staple-dmg.log" >&2; echo "给 DMG 钉票据失败；重跑：$(rerun_dmg_cmd)" >&2; exit 1; }
        xcrun stapler validate "$DMG" >>"$OUT_DIR/staple-dmg.log" 2>&1 \
            || { tail -n 20 "$OUT_DIR/staple-dmg.log" >&2; echo "DMG 的票据核对失败" >&2; exit 1; }
        echo "  DMG 的票据已钉上并核对"
        gatekeeper_check " DMG" -a -vv -t open --context context:primary-signature "$DMG" || exit 1
    fi
    echo "  ${DMG#"$OUT_DIR"/}  $(size "$DMG")（$(stat -f %z "$DMG") 字节）"
    echo "  SHA-256  $(shasum -a 256 "$DMG" | cut -d' ' -f1)"
}

# ── 自动更新的 appcast（可选，--appcast）。EdDSA 私钥在登录钥匙串里，只有 Sparkle 的 sign_update 自己去读；
# 这个脚本只经手公钥（包里的 SUPublicEDKey）和签名，两样都是公开的。
plist_value() { /usr/libexec/PlistBuddy -c "Print :$2" "$1/Contents/Info.plist" 2>/dev/null || true; }

sparkle_key_hint() {
    cat >&2 <<EOF
Sparkle 的 sign_update 没签成（它说了什么见 $OUT_DIR/sign_update.log）。多半是登录钥匙串里还没有 EdDSA 密钥：
  跑一次 Sparkle 的 generate_keys（只用跑一次：它把私钥存进登录钥匙串，并打印公钥）：
    $(printf '%q' "$SPARKLE_BIN/generate_keys")
  再把它打印的公钥给 AHOY_UPDATE_PUBLIC_KEY（--update-key，或者写进 Configs/Local.xcconfig），重新出包。
也可能是登录钥匙串被锁了，或者「允许访问钥匙串」那个弹框被拒了：
  security unlock-keychain ~/Library/Keychains/login.keychain-db
EOF
}

# sparkle_sign <文件>：打印它的 EdDSA 签名（base64）。失败返回 1，sign_update 的报错进日志文件。
sparkle_sign() {
    local out
    out="$("$SPARKLE_BIN/sign_update" -p "$1" 2>"$OUT_DIR/sign_update.log")" || return 1
    out="$(tr -d '[:space:]' <<<"$out")"
    # Ed25519 签名 64 字节 = 88 个 base64 字符
    [[ "$out" =~ ^[A-Za-z0-9+/]{86}==$ ]] || { echo "sign_update 的输出不像签名" >>"$OUT_DIR/sign_update.log"; return 1; }
    printf '%s\n' "$out"
}

# ed_verify <文件> <公钥> <签名>：验 Ed25519 签名（CryptoKit）——装在用户机器上的 Sparkle 拿包里的公钥做的
# 就是这件事。0 = 对得上，1 = 对不上，别的 = 没验成（看 ed-verify.log）。
ed_verify() {
    local src="$OUT_DIR/ed-verify.swift"
    cat >"$src" <<'SWIFT'
import CryptoKit
import Foundation
let a = CommandLine.arguments
guard a.count == 4, let key = Data(base64Encoded: a[2]), let sig = Data(base64Encoded: a[3]),
      let data = try? Data(contentsOf: URL(fileURLWithPath: a[1]), options: .mappedIfSafe),
      let pub = try? Curve25519.Signing.PublicKey(rawRepresentation: key) else { exit(2) }
exit(pub.isValidSignature(sig, for: data) ? 0 : 1)
SWIFT
    xcrun swift "$src" "$1" "$2" "$3" 2>"$OUT_DIR/ed-verify.log"
}

# ed_verify_or_explain <文件> <公钥> <签名> <说的是什么>
ed_verify_or_explain() {
    local rc=0
    ed_verify "$1" "$2" "$3" || rc=$?
    [[ $rc -eq 0 ]] && return 0
    if [[ $rc -eq 1 ]]; then
        echo "$4的签名用包里的公钥（SUPublicEDKey）验不过：钥匙串里的 EdDSA 密钥和这个包配的公钥不是一对。" >&2
        echo "这样发出去，已装的 App 会拒绝这个更新。用钥匙串里那把密钥的公钥（generate_keys 再跑一次会打印它）重新出包。" >&2
    else
        echo "没能验$4的签名（xcrun swift 退出码 ${rc}，见 $OUT_DIR/ed-verify.log）" >&2
    fi
    return 1
}

# appcast_preflight <App>：出 appcast 要的东西齐不齐。编完 App 马上查，不等到公证之后。
appcast_preflight() {
    local app="$1" feed key probe sig
    feed="$(plist_value "$app" SUFeedURL)"
    key="$(plist_value "$app" SUPublicEDKey)"
    if [[ -z "$feed" || -z "$key" ]]; then
        echo "--appcast：这个包的 Info.plist 里没有更新地址和公钥（SUFeedURL / SUPublicEDKey），它自己就不查更新。" >&2
        echo "出包时给 --update-feed 和 --update-key（或者写在 Configs/Local.xcconfig 里）。" >&2
        return 1
    fi
    [[ -n "$DOWNLOAD_BASE" ]] || DOWNLOAD_BASE="$(download_base_from_feed "$feed")"
    if [[ -z "$DOWNLOAD_BASE" ]]; then
        echo "--appcast：从更新地址推不出 DMG 放哪（它不是 https://github.com/<owner>/<repo>/releases/latest/download/…），" >&2
        echo "用 --download-url-base 明给（DMG 的地址 = <地址>/v${VERSION}/$(basename "$DMG")）。" >&2
        return 1
    fi
    if [[ ! -x "$SPARKLE_BIN/sign_update" ]]; then
        echo "--appcast：找不到 Sparkle 的 sign_update（找的是 ${SPARKLE_BIN}）。" >&2
        echo "它跟着 SwiftPM 的 Sparkle 包一起下来；在别处的话用环境变量 SPARKLE_BIN 指到那个 bin 目录。" >&2
        return 1
    fi
    probe="$OUT_DIR/appcast-probe.txt"
    printf 'ahoy appcast probe %s\n' "$BUILD_NUMBER" >"$probe"
    sig="$(sparkle_sign "$probe")" || { rm -f "$probe"; sparkle_key_hint; return 1; }
    ed_verify_or_explain "$probe" "$key" "$sig" "试签文件" || { rm -f "$probe"; return 1; }
    rm -f "$probe"
    echo "appcast：钥匙串里的 EdDSA 密钥和包里的公钥是一对；DMG 会放在 ${DOWNLOAD_BASE}/v${VERSION}/"
}

appcast_step() {
    echo "＋ 出 ${APPCAST#"$OUT_DIR"/}"
    local key build short minsys sig link=""
    key="$(plist_value "$APP" SUPublicEDKey)"
    build="$(plist_value "$APP" CFBundleVersion)"
    short="$(plist_value "$APP" CFBundleShortVersionString)"
    minsys="$(plist_value "$APP" LSMinimumSystemVersion)"
    [[ "$build" == "$BUILD_NUMBER" && "$short" == "$VERSION" && -n "$minsys" ]] \
        || { echo "包里的版本（${short} / ${build}，最低系统 ${minsys:-?}）和这次出包的（${VERSION} / ${BUILD_NUMBER}）对不上" >&2; exit 1; }
    rm -f "${APPCAST:?}"
    if ! sig="$(sparkle_sign "$DMG")"; then
        sparkle_key_hint
        echo "DMG 已经做好（${DMG}），只差 appcast。" >&2
        exit 1
    fi
    ed_verify_or_explain "$DMG" "$key" "$sig" " DMG " || exit 1
    # GitHub Release 的下载地址旁边就是那一版的发布页
    [[ "$DOWNLOAD_BASE" == */releases/download ]] && link="${DOWNLOAD_BASE%/download}/tag/v${VERSION}"
    /usr/bin/python3 -I - "$APPCAST" "$VERSION" "$BUILD_NUMBER" "$minsys" \
        "$DOWNLOAD_BASE/v${VERSION}/$(basename "$DMG")" "$sig" "$(stat -f %z "$DMG")" "$link" <<'PY'
import sys, time
from xml.sax.saxutils import escape, quoteattr
path, version, build, minsys, url, sig, length, link = sys.argv[1:9]
# Sparkle 要三段的系统版本号（14.5 → 14.5.0）
parts = (minsys.split(".") + ["0", "0"])[:3]
assert all(p.isdigit() for p in parts), f"LSMinimumSystemVersion 不像版本号：{minsys}"
lines = [
    '<?xml version="1.0" encoding="utf-8"?>',
    '<rss version="2.0" xmlns:sparkle="http://www.andymatuschak.org/xml-namespaces/sparkle">',
    "  <channel>",
    "    <title>Ahoy</title>",
    "    <item>",
    f"      <title>{escape(version)}</title>",
    f"      <pubDate>{time.strftime('%a, %d %b %Y %H:%M:%S +0000', time.gmtime())}</pubDate>",
]
if link:
    lines.append(f"      <link>{escape(link)}</link>")
lines += [
    # Sparkle 只拿 sparkle:version（= CFBundleVersion，构建号）比新旧；shortVersionString 只是给人看的
    f"      <sparkle:version>{escape(build)}</sparkle:version>",
    f"      <sparkle:shortVersionString>{escape(version)}</sparkle:shortVersionString>",
    f"      <sparkle:minimumSystemVersion>{'.'.join(parts)}</sparkle:minimumSystemVersion>",
    f"      <enclosure url={quoteattr(url)} sparkle:edSignature={quoteattr(sig)} length={quoteattr(length)}"
    ' type="application/octet-stream"/>',
    "    </item>",
    "  </channel>",
    "</rss>",
]
with open(path, "w", encoding="utf-8") as f:
    f.write("\n".join(lines) + "\n")
PY
    xmllint --noout "$APPCAST" || { echo "写出来的 appcast.xml 不是合法的 XML" >&2; exit 1; }
    echo "  DMG 的 EdDSA 签名用包里的公钥验过了"
    echo "  sparkle:version ${build}（${short}），最低系统 ${minsys}"
    echo "  enclosure       ${DOWNLOAD_BASE}/v${VERSION}/$(basename "$DMG")"
    echo "  接下来：把 $(basename "$DMG") 和 appcast.xml 一起传到 GitHub Release v${VERSION}（不是草稿、不是预发布，"
    echo "  不然 releases/latest/download/appcast.xml 指不到它）。先传 DMG，再传 appcast.xml。"
}

# ── --dmg-only：不重编，拿现成的包只做 DMG 那一步（上一次在 DMG 的公证上失败时用）。
if [[ $DMG_ONLY -eq 1 ]]; then
    [[ -d "$APP" ]] || { echo "没有现成的 ${APP}：--dmg-only 要先完整出过一次包（构建号要一样，现在是 ${BUILD_NUMBER}）" >&2; exit 1; }
    codesign --verify --deep --strict "$APP" || { echo "现成的 Ahoy.app 签名核对不过，整套重跑" >&2; exit 1; }
    # 现成的包也照查：带着这台机器路径的老包不能再包成 DMG 发出去
    bash "$REPO_ROOT/scripts/check-no-build-paths.sh" "$APP" \
        || { echo "现成的 Ahoy.app 里有这台机器的路径：整套重跑，不能只做 DMG" >&2; exit 1; }
    if [[ -n "$NOTARY_PROFILE" ]]; then
        # DMG 里的包必须是钉好票据的那份；没钉就说明上次没走到公证 App 那一步
        xcrun stapler validate "$APP" >/dev/null 2>&1 \
            || { echo "现成的 Ahoy.app 还没钉公证票据：整套重跑（带 --notarize），不能只做 DMG" >&2; exit 1; }
        notary_profile_ok || { notary_profile_hint; exit 1; }
    fi
    if [[ $MAKE_APPCAST -eq 1 ]]; then appcast_preflight "$APP" || exit 1; fi
    dmg_step
    [[ $MAKE_APPCAST -eq 1 ]] && appcast_step
    echo
    echo "完成（$((SECONDS - T0))s）。只做了 DMG 这一步。"
    echo "  $DMG"
    [[ $MAKE_APPCAST -eq 1 ]] && echo "  $APPCAST"
    exit 0
fi

# 要公证的话，先确认档案读得出来再花六分钟编包。
if [[ -n "$NOTARY_PROFILE" ]]; then
    notary_profile_ok || { notary_profile_hint; exit 1; }
    echo "公证档案「${NOTARY_PROFILE}」可用。"
fi

echo
echo "1/8 编 App（日志 $OUT_DIR/xcodebuild.log）"
print_cmd "${xcode_cmd[@]}"
run xcodebuild "${xcode_cmd[@]}"
[[ -x "$BUILT_APP/Contents/MacOS/Ahoy" ]] || { echo "xcodebuild 没产出 $BUILT_APP" >&2; exit 1; }
# 要出 appcast 的话，现在就查钥匙串里的密钥和包里的公钥（后面还有几分钟的编译和公证，别白等）。
if [[ $MAKE_APPCAST -eq 1 ]]; then appcast_preflight "$BUILT_APP" || exit 1; fi

echo "2/8 编 iroh 桥（日志 $OUT_DIR/iroh.log）"
print_cmd "${iroh_cmd[@]}"
run iroh "${iroh_cmd[@]}"
IROH_BIN="$("${iroh_cmd[@]}" --show-bin-path)/speech2agent-iroh"
[[ -x "$IROH_BIN" ]] || { echo "没编出 $IROH_BIN" >&2; exit 1; }
# iroh-ffi 是静态链进去的；哪天变成动态库，就得放进 Contents/Frameworks 并加 rpath——先停下来。
if otool -L "$IROH_BIN" | tail -n +2 | grep -vqE '^[[:space:]]+(/usr/lib/|/System/Library/)'; then
    otool -L "$IROH_BIN" >&2
    echo "speech2agent-iroh 链接了系统以外的库，要先想好它放哪" >&2; exit 1
fi

echo "3/8 编 Python 运行时 + 启动器（日志 $OUT_DIR/runtime.log）"
print_sign_cmd "${runtime_cmd[@]}"
run runtime "${runtime_cmd[@]}"

# ── 拼装。每个 Mach-O 放哪：
# - 启动器、iroh 桥：Contents/Helpers——Apple 给「App 带的命令行工具」的位置，codesign 把它当嵌套代码
#   （先签它、App 的签名封住它的 cdhash）。LaunchAgent 的 BundleProgram 指向这里。
# - libpython3.12.dylib：Contents/Frameworks——库的位置；启动器的 rpath 是 @executable_path/../Frameworks。
# - 扩展模块 .so：只能留在 Resources/ahoy-runtime/python/lib/ 下——CPython 按 sys.path 的目录找扩展模块，
#   它们得和 .py 挨着；挪到 Frameworks 要改导入机制。Resources 里的 Mach-O 按资源封进 App 的签名，
#   但每个都先单独签了（hardened runtime），codesign --verify --deep --strict 认。公证认不认等真证书（见报告）。
echo "4/8 拼装 $APP"
rm -rf "${APP:?}" "${ZIP:?}"
ditto "$BUILT_APP" "$APP"
# xcodebuild 产出的包里只该多一样嵌进来的东西：Contents/Frameworks/Sparkle.framework（自动更新，SwiftPM 的二进制包）。
extra_fw="$(ls -A "$APP/Contents/Frameworks" 2>/dev/null | grep -vx 'Sparkle.framework' || true)"
if [[ -e "$APP/Contents/Helpers" || -e "$APP/Contents/Library" || -n "$extra_fw" ]]; then
    echo "xcodebuild 产出的包里已经有 Helpers / Library，或者 Frameworks 里有 Sparkle 以外的东西，拼装前先看一眼" >&2; exit 1
fi
# Sparkle.framework：这个脚本按 2.x 的目录结构（Versions/B 下的 Autoupdate、Updater.app）给它重新签名，结构变了就停。
SPARKLE_FW="$APP/$SPARKLE_FW_REL"
SPARKLE_B="$SPARKLE_FW/Versions/B"
[[ -f "$SPARKLE_B/Sparkle" && -x "$SPARKLE_B/Autoupdate" && -d "$SPARKLE_B/Updater.app" && -L "$SPARKLE_FW/Versions/Current" ]] \
    || { echo "包里的 Sparkle.framework 不是预期的结构（Versions/B/{Sparkle,Autoupdate,Updater.app}）：Sparkle 升级了？对着它的文档改第 4、6 步" >&2; exit 1; }
# 两个 XPC 服务（Installer.xpc、Downloader.xpc）只有沙盒 App 才用（要在 Info.plist 里开 SUEnableInstallerLauncherService /
# SUEnableDownloaderService）。Ahoy 不开沙盒，Sparkle 的文档（Sandboxing › Removing XPC Services）说可以删：
# 少两个要签名、要公证的可执行文件。删的是实体目录和框架顶层那个替身。
rm -rf "${SPARKLE_B:?}/XPCServices" "${SPARKLE_FW:?}/XPCServices"
ditto "$RUNTIME_OUT/Contents" "$APP/Contents"
ditto "$IROH_BIN" "$APP/Contents/Helpers/speech2agent-iroh"
# swift build 的 release 也带 -g，链接器把调试表（每个 .o、libiroh_ffi.a 里每个成员的绝对路径）留在二进制里，
# 而 SwiftPM 不像 Xcode 那样出完 .dSYM 再 strip。只 strip 包里这份（-S：只去调试符号，别的不动；第 6 步重新签名）；
# iroh-build/ 里那份原样留着，本机要看崩溃栈还用得上。
strip -S "$APP/Contents/Helpers/speech2agent-iroh"
mkdir -p "$APP/Contents/Library/LaunchAgents"
BUNDLE_ID="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleIdentifier' "$APP/Contents/Info.plist")"
for f in "$AGENTS_SRC"/*.plist; do
    plutil -lint -s "$f"
    assoc="$(/usr/libexec/PlistBuddy -c 'Print :AssociatedBundleIdentifiers:0' "$f")"
    [[ "$assoc" == "$BUNDLE_ID" ]] || { echo "$f 的 AssociatedBundleIdentifiers 是 ${assoc}，App 是 $BUNDLE_ID" >&2; exit 1; }
    prog="$(/usr/libexec/PlistBuddy -c 'Print :BundleProgram' "$f")"
    [[ -x "$APP/$prog" ]] || { echo "$f 的 BundleProgram $prog 在包里不存在" >&2; exit 1; }
    cp "$f" "$APP/Contents/Library/LaunchAgents/"
done
# 许可证和第三方声明：放在 Resources 里（第 6 步 App 的签名把它们一起封住）。
for f in "${LEGAL_FILES[@]}"; do
    cp "$f" "$APP/Contents/Resources/"
done
# DerivedData 里那份编出来的 Ahoy.app 和成品是同一个 bundle id，而且能直接启动。留着的话 LaunchServices 可能
# 挑中它而不是你装的那份（出过一次：另一个账号上被拉起来的是这份没带运行时的半成品，查了一个钟头）。
# 拼完就删；.dSYM 和其余中间产物留着，下次 xcodebuild 照样增量，只是重新链接、拷一遍。
# 只删叫 Ahoy.app 的：DerivedData 里还有 Sparkle 的 Updater.app（SwiftPM 解出来的那份框架里），那是别的 bundle id，
# 删了它下次增量编出来的 Sparkle.framework 就是残的。
while IFS= read -r -d '' stray; do
    rm -rf "${stray:?}"
    echo "  已删中间产物 ${stray#"$OUT_DIR"/}（不留第二份能启动的 Ahoy）"
done < <(find "$DERIVED" -type d -name 'Ahoy.app' -prune -print0)

echo "5/8 写运行时清单 Contents/$MANIFEST_REL"
LAUNCHER="$APP/Contents/Helpers/Ahoy Services"
PLAN="$("$LAUNCHER" --print-plan ws)"
plan_value() { sed -n "s/^$1=//p" <<<"$PLAN"; }
PYVER="$(plan_value python_version)"
[[ "$(plan_value version)" == "$VERSION" && "$(plan_value build)" == "$BUILD_NUMBER" ]] \
    || { echo "启动器报的版本 / 构建号和这次出包的不一样：" >&2; echo "$PLAN" >&2; exit 1; }
/usr/bin/python3 -I - "$APP/Contents/$MANIFEST_REL" "$VERSION" "$BUILD_NUMBER" "$GIT_SHA" "$PYVER" "$BUNDLE_ID" <<'PY'
import json, sys
path, version, build, sha, pyver, bundle_id = sys.argv[1:7]
launcher = "Helpers/Ahoy Services"
manifest = {
    # 形状改了就加 1；App 的 ServiceModeChoice 现在只看文件在不在。
    "format": 1,
    "version": version,
    "build": build,
    "git_commit": sha,
    "bundle_identifier": bundle_id,
    "arch": "arm64",
    "python": {"implementation": "cpython", "version": pyver, "distribution": "python-build-standalone"},
    # 相对 Contents/。和启动器编进去的位置（apps/AhoyServices/Sources/plan.h）是同一套，下面第 7 步逐条核对。
    "layout": {
        "launcher": launcher,
        "libpython": "Frameworks/libpython3.12.dylib",
        "python_home": "Resources/ahoy-runtime/python",
        "site_packages": "Resources/ahoy-runtime/python/lib/python3.12/site-packages",
        "iroh_helper": "Helpers/speech2agent-iroh",
        "launch_agents": "Library/LaunchAgents",
    },
    # 三个 LaunchAgent：label、程序（相对 Contents/）、参数；ws / task 是启动器在进程里跑的模块。
    "entry_points": {
        "ws": {"label": "com.speech2agent.app.wsgateway", "program": launcher, "arguments": ["ws"],
               "module": "voice_gateway.ws_server"},
        "task": {"label": "com.speech2agent.app.taskserver", "program": launcher, "arguments": ["task"],
                 "module": "task_server"},
        "iroh": {"label": "com.speech2agent.app.irohbridge", "program": "Helpers/speech2agent-iroh",
                 "arguments": ["serve", "--bundled"]},
    },
}
with open(path, "w", encoding="utf-8") as f:
    json.dump(manifest, f, ensure_ascii=False, indent=2)
    f.write("\n")
PY

# ── 包里不能有这台机器的路径。签名之前查：查出来就停，不给一个带着用户名的包盖章、更不送去公证。
# 查不过先看 check-no-build-paths.sh 打出来的是哪类文件，再对着上面 xcode_cmd 那段注释找是哪条路漏的。
bash "$REPO_ROOT/scripts/check-no-build-paths.sh" "$APP" || exit 1

echo "6/8 签名（由内而外，hardened runtime，${SIGN_NOTE}）"
# 运行时（每个 .so、libpython、启动器）第 3 步已经用同一个身份签好了；这里签 iroh 桥，最后签 App 本身
# （App 的签名封住 Helpers 里两个程序的 cdhash 和 Resources 里的每个文件，包括清单）。不用 --deep。
codesign --force --sign "$SIGN_ID" --options runtime "$TS_FLAG" --identifier com.speech2agent.irohbridge \
    --entitlements "$IROH_ENTITLEMENTS" "$APP/Contents/Helpers/speech2agent-iroh"
# Sparkle.framework：SwiftPM 给的是 ad-hoc 签的，xcodebuild 嵌进来时只重签了框架那一层，里面的 Autoupdate 和
# Updater.app 没动；上面又删了 XPC 服务。照 Sparkle 文档（Sandboxing › Code Signing）给的顺序和写法重签：
# 先里面两个程序，再框架本身；都带 hardened runtime，不带 entitlements，不用 --deep。
codesign --force --sign "$SIGN_ID" --options runtime "$TS_FLAG" "$SPARKLE_B/Autoupdate"
codesign --force --sign "$SIGN_ID" --options runtime "$TS_FLAG" "$SPARKLE_B/Updater.app"
codesign --force --sign "$SIGN_ID" --options runtime "$TS_FLAG" "$SPARKLE_FW"
codesign --force --sign "$SIGN_ID" --options runtime "$TS_FLAG" --entitlements "$APP_ENTITLEMENTS" "$APP"

echo "7/8 核对"
codesign --verify --deep --strict "$APP" || { codesign --verify --deep --strict -vvv "$APP" >&2; exit 1; }
echo "  codesign --verify --deep --strict：通过"
# 每个可执行文件：identifier、flags（要有 runtime）、entitlements。不打 TeamIdentifier / Authority。
for exe in "$APP" "$LAUNCHER" "$APP/Contents/Helpers/speech2agent-iroh" "$SPARKLE_B/Autoupdate" "$SPARKLE_B/Updater.app"; do
    info="$(codesign -d --verbose=2 "$exe" 2>&1)"
    ident="$(sed -n 's/^Identifier=//p' <<<"$info")"
    flags="$(sed -n 's/.*flags=0x[0-9a-f]*(\([^)]*\)).*/\1/p' <<<"$info")"
    ents="$(codesign -d --entitlements - --xml "$exe" 2>/dev/null | plutil -convert json -o - - 2>/dev/null || echo '{}')"
    [[ "$flags" == *runtime* ]] || { echo "  $exe 没有 hardened runtime" >&2; exit 1; }
    echo "  ${exe#"$OUT_DIR"/}：${ident}，flags ${flags}，entitlements $ents"
done
bad=0
while IFS= read -r -d '' f; do
    if file -b "$f" | grep -q 'Mach-O'; then
        codesign --verify --strict "$f" 2>/dev/null || { echo "  签名核对失败：$f" >&2; bad=1; }
        # 先存下来再 grep：直接接管道的话 grep -q 提前退出，codesign 吃 SIGPIPE，pipefail 会当成失败
        sig="$(codesign -d --verbose=2 "$f" 2>&1 || true)"
        [[ "$sig" == *flags=*runtime* ]] || { echo "  没有 hardened runtime：$f" >&2; bad=1; }
    fi
done < <(find "$APP/Contents" -type f \( -perm -u+x -o -name '*.so' -o -name '*.dylib' \) -print0)
[[ $bad -eq 0 ]] || exit 1
echo "  每个 Mach-O 都签了、都带 hardened runtime"
if [[ "$SIGN_ID" != "-" ]]; then
    spctl -a -t exec -vv "$APP" 2>&1 | grep -v -i 'origin=' || true   # 没公证之前多半是 rejected；origin 行有 Team ID
fi
bash "$REPO_ROOT/scripts/check-version.sh" "$APP/Contents/$MANIFEST_REL" | tail -n 2
# Info.plist：版本和构建号（自动更新只比 CFBundleVersion）、自动更新那几个键。
[[ "$(plist_value "$APP" CFBundleVersion)" == "$BUILD_NUMBER" && "$(plist_value "$APP" CFBundleShortVersionString)" == "$VERSION" ]] \
    || { echo "Info.plist 的版本 / 构建号不是 ${VERSION} / ${BUILD_NUMBER}" >&2; exit 1; }
[[ ! -e "$SPARKLE_B/XPCServices" && ! -L "$SPARKLE_FW/XPCServices" ]] || { echo "Sparkle 的 XPC 服务还在包里" >&2; exit 1; }
[[ "$(plist_value "$APP" SUAutomaticallyUpdate)" == false && "$(plist_value "$APP" SUAllowsAutomaticUpdates)" == false ]] \
    || { echo "Info.plist 允许静默安装更新（SUAutomaticallyUpdate / SUAllowsAutomaticUpdates 要都是 false）" >&2; exit 1; }
feed_in_app="$(plist_value "$APP" SUFeedURL)"
key_in_app="$(plist_value "$APP" SUPublicEDKey)"
if [[ -n "$feed_in_app" && "$key_in_app" =~ ^[A-Za-z0-9+/]{43}=$ && "$feed_in_app" == https://?* ]]; then
    echo "  自动更新：开，查 ${feed_in_app}"
elif [[ -z "$feed_in_app" && -z "$key_in_app" ]]; then
    echo "  自动更新：关（没配更新地址和公钥；这个包不查更新，菜单里没有「检查更新…」）"
else
    echo "Info.plist 里的更新地址 / 公钥不成对或者不像样（SUFeedURL / SUPublicEDKey）：这个包查不了更新" >&2; exit 1
fi
# 清单里的布局和包对得上（启动器自己算的 python_home 也一样）
/usr/bin/python3 -I - "$APP/Contents" "$(plan_value python_home)" <<'PY'
import json, os, sys
contents, plan_home = sys.argv[1:3]
m = json.load(open(os.path.join(contents, "Resources/ahoy-runtime/ahoy-runtime.json")))
for key, rel in m["layout"].items():
    assert os.path.exists(os.path.join(contents, rel)), f"清单 layout.{key} = {rel} 在包里不存在"
# samefile 而不是比字符串：大小写不敏感的盘上 /Users/x/projects 和 /Users/x/Projects 是同一个目录
assert os.path.samefile(os.path.join(contents, m["layout"]["python_home"]), plan_home), \
    f"启动器的 python_home {plan_home} 和清单不一致"
for name, ep in m["entry_points"].items():
    plist = os.path.join(contents, m["layout"]["launch_agents"], ep["label"] + ".plist")
    assert os.path.exists(plist), f"{name} 的 plist {plist} 不在包里"
print("  清单和包的布局一致")
PY
# 在包里真跑一遍：启动器自检（hardened runtime + 这次的 entitlements）、iroh 桥报版本。跑之前之后各算一次
# 包的指纹，确认没往包里写任何东西（.pyc、日志……）。
tree_hash() { (cd "$APP" && find . -type f -print0 | LC_ALL=C sort -z | xargs -0 shasum -a 256 | shasum -a 256 | cut -d' ' -f1); }
before="$(tree_hash)"
"$LAUNCHER" selfcheck
"$APP/Contents/Helpers/speech2agent-iroh" version | sed 's/^/  iroh：/'
after="$(tree_hash)"
[[ "$before" == "$after" ]] || { echo "跑完之后包变了（有东西往包里写）" >&2; exit 1; }
codesign --verify --deep --strict "$APP"
echo "  跑完包没变（${before}），签名仍然完好"

echo "8/8 大小"
ditto -c -k --sequesterRsrc --keepParent "$APP" "$ZIP"
echo "  Ahoy.app        $(size "$APP")（App 本身 $(size "$APP/Contents/MacOS")，Python 运行时 $(size "$APP/Contents/Resources/ahoy-runtime")，Frameworks（libpython + Sparkle）$(size "$APP/Contents/Frameworks")，Helpers $(size "$APP/Contents/Helpers")）"
echo "  Ahoy.zip        $(size "$ZIP")（ditto 压缩，没公证，只用来看下载大小）"

[[ -n "$NOTARY_PROFILE" ]] && notarize_app
[[ $MAKE_DMG -eq 1 ]] && dmg_step
[[ $MAKE_APPCAST -eq 1 ]] && appcast_step

echo
if [[ -n "$NOTARY_PROFILE" ]]; then
    echo "完成（$((SECONDS - T0))s）。已公证并钉票据；没有注册任何 LaunchAgent。"
else
    echo "完成（$((SECONDS - T0))s）。没有公证、没有注册任何 LaunchAgent。"
fi
echo "  $APP"
[[ $MAKE_DMG -eq 1 ]] && echo "  $DMG"
[[ $MAKE_APPCAST -eq 1 ]] && echo "  $APPCAST"
exit 0
