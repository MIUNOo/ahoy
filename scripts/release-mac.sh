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
#   DerivedData/、iroh-build/、runtime/   中间产物，留着下次增量编（DerivedData 里编出来的 Ahoy.app 拼完就删，见第 4 步）
#   *.log
#
# 包里的布局（为什么这样放见 docs 那篇 §7.2，和下面 assemble 那段的注释）：
#   Contents/MacOS/Ahoy                                  App 本身（xcodebuild Release）
#   Contents/Helpers/Ahoy Services                       启动器：进程里嵌 CPython，跑网关 / 任务服务
#   Contents/Helpers/speech2agent-iroh                   iroh 桥（apps/IrohBridge）
#   Contents/Frameworks/libpython3.12.dylib              启动器经 rpath 链接
#   Contents/Resources/ahoy-runtime/ahoy-runtime.json    运行时清单（App 靠它判定「打包模式」，ServiceModeChoice）
#   Contents/Resources/ahoy-runtime/python/lib/…         标准库 + site-packages（含 .so）
#   Contents/Library/LaunchAgents/com.speech2agent.app.{wsgateway,taskserver,irohbridge}.plist
#
# 签名：默认 ad-hoc（-，不要任何 Apple 账号），此时不带时间戳，启动器多带 disable-library-validation
# （ad-hoc 没有 Team ID，库校验过不去；见 apps/AhoyServices/AhoyServices-adhoc.entitlements）。
# 给了真身份就带 --timestamp，启动器的 entitlements 是空的。每个可执行文件的 entitlements 都是仓库里的文件：
#   App                apps/Speech2Agent/Configs/AhoyMac.entitlements（麦克风）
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
IROH_ENTITLEMENTS="$IROH_DIR/speech2agent-iroh.entitlements"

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
while [[ $# -gt 0 ]]; do
    case "$1" in
        --dry-run) DRY_RUN=1 ;;
        --allow-dirty) ALLOW_DIRTY=1 ;;
        --sign) SIGN_ID="${2:?--sign 后面要跟签名身份（ad-hoc 用 -）}"; shift ;;
        --notarize) NOTARY_PROFILE="${2:?--notarize 后面要跟钥匙串档案名（xcrun notarytool store-credentials 存的那个）}"; shift ;;
        --dmg) MAKE_DMG=1 ;;
        --dmg-only) MAKE_DMG=1; DMG_ONLY=1 ;;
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

if [[ "$SIGN_ID" == "-" ]]; then
    SIGN_NOTE="ad-hoc（-）"
    TS_FLAG="--timestamp=none"
else
    SIGN_NOTE="给定的身份（不打印：里面有 Team ID）"
    TS_FLAG="--timestamp"
fi

# ── 构建号：默认提交数，单调递增（和 release-ios.sh 一样）。
if [[ -z "$BUILD_NUMBER" ]]; then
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
BUILT_APP="$DERIVED/Build/Products/$CONFIGURATION/Ahoy.app"
MANIFEST_REL="Resources/ahoy-runtime/ahoy-runtime.json"

xcode_cmd=(xcodebuild build
    -project "$PROJECT" -scheme "$SCHEME" -configuration "$CONFIGURATION"
    -destination 'generic/platform=macOS'
    -derivedDataPath "$DERIVED"
    "ARCHS=arm64" "ONLY_ACTIVE_ARCH=NO"
    "CURRENT_PROJECT_VERSION=$BUILD_NUMBER"
    "CODE_SIGN_IDENTITY=-")
iroh_cmd=(swift build -c release --arch arm64 --package-path "$IROH_DIR" --scratch-path "$IROH_BUILD")
runtime_cmd=(bash "$REPO_ROOT/scripts/build-python-bundle.sh" "$RUNTIME_OUT"
    --sign "$SIGN_ID" --version "$VERSION" --build "$BUILD_NUMBER")

print_cmd() { printf '  '; printf '%q ' "$@"; printf '\n'; }
# 打印签名命令时把身份换成占位（身份里有 Team ID）
print_sign_cmd() { local a=() x; for x in "$@"; do [[ "$x" == "$SIGN_ID" && "$SIGN_ID" != "-" ]] && x="<identity>"; a+=("$x"); done; print_cmd "${a[@]}"; }

echo "Ahoy.app ${VERSION}（构建号 ${BUILD_NUMBER}，${GIT_SHA:0:12}），签名：${SIGN_NOTE}。"
echo "产物目录：$OUT_DIR"

# 重跑「只做 DMG」那一步的命令（身份不打印：里面有 Team ID）。
rerun_dmg_cmd() {
    local s="bash ./scripts/release-mac.sh $BUILD_NUMBER --dmg-only"
    [[ "$SIGN_ID" != "-" ]] && s+=' --sign "<同一个签名身份>"'
    [[ -n "$NOTARY_PROFILE" ]] && s+=" --notarize $(printf '%q' "$NOTARY_PROFILE")"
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

if [[ $DRY_RUN -eq 1 && $DMG_ONLY -eq 1 ]]; then
    echo
    echo "[dry-run] --dmg-only：跳过第 1–8 步，用现成的 ${APP}（先核对签名；要公证的话它得已经钉了票据）"
    dry_run_dmg
    exit 0
fi

if [[ $DRY_RUN -eq 1 ]]; then
    echo
    echo "[dry-run] 1. 编 App（Release，arm64，hardened runtime + Configs/AhoyMac.entitlements；先 ad-hoc，第 6 步重签）："
    print_cmd "${xcode_cmd[@]}"
    echo "[dry-run] 2. 编 iroh 桥（单独的 scratch 目录，不碰 apps/IrohBridge/.build）："
    print_cmd "${iroh_cmd[@]}"
    echo "[dry-run] 3. 编 Python 运行时 + 启动器 Ahoy Services，并签名（${SIGN_NOTE}）、自检："
    print_sign_cmd "${runtime_cmd[@]}"
    echo "[dry-run] 4. 拼装：ditto $BUILT_APP → ${APP}；并入 runtime/Contents（Helpers、Frameworks、Resources/ahoy-runtime）；"
    echo "          iroh 桥 → Contents/Helpers/speech2agent-iroh；$AGENTS_SRC/*.plist → Contents/Library/LaunchAgents/"
    echo "          拼完删掉 $DERIVED 里编出来的 *.app（同一个 bundle id 不留第二份能启动的；.dSYM 留着）"
    echo "[dry-run] 5. 写运行时清单 Contents/${MANIFEST_REL}（版本、构建号、Python 版本、布局、入口）"
    echo "[dry-run] 6. 由内而外签名（--options runtime ${TS_FLAG}）："
    print_sign_cmd codesign --force --sign "$SIGN_ID" --options runtime "$TS_FLAG" --identifier com.speech2agent.irohbridge \
        --entitlements "$IROH_ENTITLEMENTS" "$APP/Contents/Helpers/speech2agent-iroh"
    echo "    （运行时的 .so / libpython / 启动器在第 3 步已签）"
    print_sign_cmd codesign --force --sign "$SIGN_ID" --options runtime "$TS_FLAG" --entitlements "$APP_ENTITLEMENTS" "$APP"
    echo "[dry-run] 7. 核对：codesign --verify --deep --strict；每个可执行文件的 entitlements；check-version.sh 带清单；"
    echo "          在包里跑一遍 Ahoy Services selfcheck（hardened runtime 下）、speech2agent-iroh version；包里没被写过"
    echo "[dry-run] 8. 报大小：du、ditto -c -k 压一份 $ZIP"
    [[ -n "$NOTARY_PROFILE" ]] && dry_run_notarize_app
    [[ $MAKE_DMG -eq 1 ]] && dry_run_dmg
    exit 0
fi

[[ "$(uname -s)" == Darwin && "$(uname -m)" == arm64 ]] || { echo "要在 Apple 芯片的 Mac 上出包（运行时只有 arm64）" >&2; exit 1; }
for f in "$APP_ENTITLEMENTS" "$IROH_ENTITLEMENTS" "$AGENTS_SRC"/*.plist; do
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

# ── --dmg-only：不重编，拿现成的包只做 DMG 那一步（上一次在 DMG 的公证上失败时用）。
if [[ $DMG_ONLY -eq 1 ]]; then
    [[ -d "$APP" ]] || { echo "没有现成的 ${APP}：--dmg-only 要先完整出过一次包（构建号要一样，现在是 ${BUILD_NUMBER}）" >&2; exit 1; }
    codesign --verify --deep --strict "$APP" || { echo "现成的 Ahoy.app 签名核对不过，整套重跑" >&2; exit 1; }
    if [[ -n "$NOTARY_PROFILE" ]]; then
        # DMG 里的包必须是钉好票据的那份；没钉就说明上次没走到公证 App 那一步
        xcrun stapler validate "$APP" >/dev/null 2>&1 \
            || { echo "现成的 Ahoy.app 还没钉公证票据：整套重跑（带 --notarize），不能只做 DMG" >&2; exit 1; }
        notary_profile_ok || { notary_profile_hint; exit 1; }
    fi
    dmg_step
    echo
    echo "完成（$((SECONDS - T0))s）。只做了 DMG 这一步。"
    echo "  $DMG"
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
if [[ -e "$APP/Contents/Helpers" || -e "$APP/Contents/Frameworks" || -e "$APP/Contents/Library" ]]; then
    echo "xcodebuild 产出的包里已经有 Helpers / Frameworks / Library，拼装前先看一眼" >&2; exit 1
fi
ditto "$RUNTIME_OUT/Contents" "$APP/Contents"
ditto "$IROH_BIN" "$APP/Contents/Helpers/speech2agent-iroh"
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
# DerivedData 里那份编出来的 Ahoy.app 和成品是同一个 bundle id，而且能直接启动。留着的话 LaunchServices 可能
# 挑中它而不是你装的那份（出过一次：另一个账号上被拉起来的是这份没带运行时的半成品，查了一个钟头）。
# 拼完就删；.dSYM 和其余中间产物留着，下次 xcodebuild 照样增量，只是重新链接、拷一遍。
while IFS= read -r -d '' stray; do
    rm -rf "${stray:?}"
    echo "  已删中间产物 ${stray#"$OUT_DIR"/}（不留第二份能启动的 Ahoy）"
done < <(find "$DERIVED" -type d -name '*.app' -prune -print0)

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

echo "6/8 签名（由内而外，hardened runtime，${SIGN_NOTE}）"
# 运行时（每个 .so、libpython、启动器）第 3 步已经用同一个身份签好了；这里签 iroh 桥，最后签 App 本身
# （App 的签名封住 Helpers 里两个程序的 cdhash 和 Resources 里的每个文件，包括清单）。不用 --deep。
codesign --force --sign "$SIGN_ID" --options runtime "$TS_FLAG" --identifier com.speech2agent.irohbridge \
    --entitlements "$IROH_ENTITLEMENTS" "$APP/Contents/Helpers/speech2agent-iroh"
codesign --force --sign "$SIGN_ID" --options runtime "$TS_FLAG" --entitlements "$APP_ENTITLEMENTS" "$APP"

echo "7/8 核对"
codesign --verify --deep --strict "$APP" || { codesign --verify --deep --strict -vvv "$APP" >&2; exit 1; }
echo "  codesign --verify --deep --strict：通过"
# 每个可执行文件：identifier、flags（要有 runtime）、entitlements。不打 TeamIdentifier / Authority。
for exe in "$APP" "$LAUNCHER" "$APP/Contents/Helpers/speech2agent-iroh"; do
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
echo "  Ahoy.app        $(size "$APP")（App 本身 $(size "$APP/Contents/MacOS")，Python 运行时 $(size "$APP/Contents/Resources/ahoy-runtime")，libpython $(size "$APP/Contents/Frameworks")，Helpers $(size "$APP/Contents/Helpers")）"
echo "  Ahoy.zip        $(size "$ZIP")（ditto 压缩，没公证，只用来看下载大小）"

[[ -n "$NOTARY_PROFILE" ]] && notarize_app
[[ $MAKE_DMG -eq 1 ]] && dmg_step

echo
if [[ -n "$NOTARY_PROFILE" ]]; then
    echo "完成（$((SECONDS - T0))s）。已公证并钉票据；没有注册任何 LaunchAgent。"
else
    echo "完成（$((SECONDS - T0))s）。没有公证、没有注册任何 LaunchAgent。"
fi
echo "  $APP"
[[ $MAKE_DMG -eq 1 ]] && echo "  $DMG"
exit 0
