#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# iPhone App 出包（2026-12-03，TestFlight）：本机归档 + 导出一个能传 App Store Connect 的 .ipa，
# **不上传**。上传是手动的最后一步（脚本结尾会打印怎么做）。
#
#   bash ./scripts/release-ios.sh                # 构建号 = 当前提交数
#   bash ./scripts/release-ios.sh 42             # 指定构建号
#   bash ./scripts/release-ios.sh --dry-run      # 只打印要跑的命令
#   bash ./scripts/release-ios.sh --allow-dirty  # 工作区有改动也照样出（默认拒绝）
#
# 出的是**上架包**：归档命令上带 AHOY_STORE_BUILD=YES（Swift 编译条件 STORE_BUILD，代码里看
# BuildFlavor.isStore）——包里没有「值班」（后台循环播静音保活，审核会拒）。平时在 Xcode 里
# 编的、别人自己编的都是 NO，值班照旧在。
# 同时带 AHOY_PUSH=YES（真推送：包里带 Configs/AhoyPush.entitlements、Swift 编译条件 PUSH_ENABLED，
# 代码里看 BuildFlavor.hasPush）。中继地址从构建设置 AHOY_PUSH_RELAY_URL 读（写在 Local.xcconfig 里），
# 空的就拒绝出包——开着推送却没有中继的包，推送一条都登记不上。
#
# 前提：
# - apps/Speech2Agent/Configs/Local.xcconfig 里填了 DEVELOPMENT_TEAM（和 AHOY_IOS_BUNDLE_ID，
#   如果不用默认 bundle id）。脚本从构建设置里读 Team，不在这里写死。
# - 同一个文件里填了 AHOY_PUSH_RELAY_URL（写法 https:/$()/relay.example.com，见 Local.xcconfig.example），
#   App ID 上开了 Push Notifications 和 Time Sensitive Notifications。
# - 本机已有能签这个 bundle id 的证书和描述文件（在 Xcode 里登录过付费账号、用这个 Team 编过一次真机）。
#   脚本**不带** -allowProvisioningUpdates，不会替你在开发者账号上建证书 / App ID / 描述文件；
#   缺了就会报错，去 Xcode 里处理，或者直接用 Organizer 走「Distribute App」。
#
# 产物在 build/ios-release/<版本>-<构建号>/（已在 .gitignore 里）：
#   Ahoy.xcarchive   归档（Xcode → Window → Organizer 里能看到）
#   export/Ahoy.ipa  导出的包（method app-store-connect、destination export：写到本地，不上传）
#   ExportOptions.plist、*.log
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP_DIR="$REPO_ROOT/apps/Speech2Agent"
PROJECT="$APP_DIR/Speech2Agent.xcodeproj"
SCHEME="Speech2Agent-iOS"
CONFIGURATION="Release"

if [[ -z "${DEVELOPER_DIR:-}" && -d /Applications/Xcode.app/Contents/Developer ]]; then
    export DEVELOPER_DIR=/Applications/Xcode.app/Contents/Developer
fi

usage() {
    sed -n '3,30p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

DRY_RUN=0
ALLOW_DIRTY=0
BUILD_NUMBER=""
while [[ $# -gt 0 ]]; do
    case "$1" in
        --dry-run) DRY_RUN=1 ;;
        --allow-dirty) ALLOW_DIRTY=1 ;;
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

# ── 构建号：默认提交数，单调递增。App Store Connect 要求同一个版本号下构建号只增不减。
if [[ -z "$BUILD_NUMBER" ]]; then
    BUILD_NUMBER="$(git rev-list --count HEAD)"
fi
if ! [[ "$BUILD_NUMBER" =~ ^[0-9]+(\.[0-9]+){0,2}$ ]]; then
    echo "构建号要是数字（比如 42 或 42.1），收到的是：$BUILD_NUMBER" >&2
    exit 2
fi

# ── 工作区要干净：包里是什么，得能从某个提交原样复现。
# 已跟踪文件的改动全算；未跟踪文件只算 App 目录里的（XcodeGen 按文件夹收源码，多一个文件就进包）。
dirty="$(git status --porcelain --untracked-files=no; git status --porcelain --untracked-files=all -- "$APP_DIR" | grep '^??' || true)"
if [[ -n "$dirty" ]]; then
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

# ── 从构建设置里读版本号、bundle id、Team（不在脚本里写 Team ID，也不打印它）。
setting() { awk -F ' = ' -v key="$1" '$1 ~ "^ *"key"$" { print $2; exit }' <<<"$SETTINGS"; }
# 读构建设置本身不改任何东西，--dry-run 也照读，打印出来的命令才是真会跑的那条。
# 带上和归档时一样的开关，读到的才是上架包的设置（entitlements 路径、编译条件）。
STORE_FLAGS=("AHOY_STORE_BUILD=YES" "AHOY_PUSH=YES")
SETTINGS="$(xcodebuild -showBuildSettings -project "$PROJECT" -scheme "$SCHEME" \
    -configuration "$CONFIGURATION" -destination 'generic/platform=iOS' "${STORE_FLAGS[@]}" 2>/dev/null)"
MARKETING_VERSION="$(setting MARKETING_VERSION)"
BUNDLE_ID="$(setting PRODUCT_BUNDLE_IDENTIFIER)"
TEAM_ID="$(setting DEVELOPMENT_TEAM)"
if [[ -z "$BUNDLE_ID" || -z "$MARKETING_VERSION" ]]; then
    echo "读不到 PRODUCT_BUNDLE_IDENTIFIER / MARKETING_VERSION，构建设置不对劲。" >&2
    exit 1
fi
if [[ -z "$TEAM_ID" ]]; then
    echo "构建设置里没有 DEVELOPMENT_TEAM。先填 apps/Speech2Agent/Configs/Local.xcconfig：" >&2
    echo "  cd apps/Speech2Agent/Configs && cp Local.xcconfig.example Local.xcconfig" >&2
    if [[ $DRY_RUN -eq 0 ]]; then exit 1; fi
    TEAM_ID="<DEVELOPMENT_TEAM>"
    team_note="Team 没填"
else
    team_note="Team 已从构建设置读到"
fi

# ── 真推送：中继地址和 entitlements（地址不是秘密，照常打印）。
RELAY_URL="$(setting AHOY_PUSH_RELAY_URL)"
ENTITLEMENTS="$(setting CODE_SIGN_ENTITLEMENTS)"
if [[ ! "$RELAY_URL" =~ ^https://[^/]+ ]]; then
    if [[ -z "$RELAY_URL" ]]; then
        echo "构建设置里没有 AHOY_PUSH_RELAY_URL。上架包开着推送，必须有中继地址。在 apps/Speech2Agent/Configs/Local.xcconfig 里写：" >&2
    else
        echo "AHOY_PUSH_RELAY_URL 不是 https 地址（读到的是「${RELAY_URL}」）。xcconfig 里 // 是注释开头，要这样写：" >&2
    fi
    echo '  AHOY_PUSH_RELAY_URL = https:/$()/relay.example.com' >&2
    if [[ $DRY_RUN -eq 0 ]]; then exit 1; fi
    push_note="推送开，**中继地址缺失或不对，真跑会拒绝**"
else
    push_note="推送开，中继 ${RELAY_URL}"
fi
if [[ -z "$ENTITLEMENTS" ]]; then
    echo "AHOY_PUSH=YES 但 CODE_SIGN_ENTITLEMENTS 是空的：project.yml 的推送设置不对劲。" >&2
    if [[ $DRY_RUN -eq 0 ]]; then exit 1; fi
fi

OUT_DIR="$REPO_ROOT/build/ios-release/${MARKETING_VERSION}-${BUILD_NUMBER}"
ARCHIVE="$OUT_DIR/Ahoy.xcarchive"
EXPORT_DIR="$OUT_DIR/export"
EXPORT_OPTIONS="$OUT_DIR/ExportOptions.plist"
DERIVED="$OUT_DIR/DerivedData"

echo "版本 ${MARKETING_VERSION}（构建号 ${BUILD_NUMBER}），bundle id ${BUNDLE_ID}，${team_note}。"
echo "上架包：值班关；${push_note}；entitlements ${ENTITLEMENTS:-（空）}。"
echo "产物目录：$OUT_DIR"

# ── 包里不带这台机器的路径（用户名、目录结构），和 release-mac.sh 同一套：
# 源文件路径的字面量（Swift 的 #file / #filePath，C 的 __FILE__）和调试信息里的路径，编译时用
# -file-prefix-map / -ffile-prefix-map 把仓库根换成「.」（DerivedData 在仓库里，一并盖住；随 uploadSymbols
# 传给苹果的 .dSYM 里也就不是绝对路径了）。仓库根有两种写法都要换：APFS 不分大小写，脚本拿到的是你 cd 时
# 敲的那个，Xcode 给编译器的是盘上真正的大小写——/bin/pwd -P 给后一种（bash 内建的 pwd -P 照抄 $PWD）。
# 链接器留的调试表（每个 .o 的绝对路径）归档时 Xcode 本来就会 strip，不用另外管。
# 只在出包时带（命令行上的构建设置），平时在 Xcode 里编、跑单测都不受影响——单测靠 #filePath 找仓库里的文件。
# 归档之后、导出之前 check-no-build-paths.sh 把归档里的 App 整个扫一遍，还有就不导出。
REPO_REAL="$(/bin/pwd -P)"
PREFIX_ROOTS=("$REPO_ROOT")
[[ "$REPO_REAL" != "$REPO_ROOT" ]] && PREFIX_ROOTS+=("$REPO_REAL")
swift_prefix_flags=""   # 给 OTHER_SWIFT_FLAGS（一个字符串，Xcode 自己按引号拆）
c_prefix_flags=""       # 给 OTHER_CFLAGS
for root in "${PREFIX_ROOTS[@]}"; do
    [[ "$root" != *[\"\\]* ]] || { echo "仓库路径里有引号或反斜杠，没法安全地传给编译器：$root" >&2; exit 1; }
    swift_prefix_flags+=" -file-prefix-map \"$root=.\""
    c_prefix_flags+=" \"-ffile-prefix-map=$root=.\""
done

archive_cmd=(xcodebuild archive
    -project "$PROJECT" -scheme "$SCHEME" -configuration "$CONFIGURATION"
    -destination 'generic/platform=iOS'
    -archivePath "$ARCHIVE"
    -derivedDataPath "$DERIVED"
    "CURRENT_PROJECT_VERSION=$BUILD_NUMBER"
    "${STORE_FLAGS[@]}"
    # \$(inherited)：工程和 SwiftPM 包自己设的旗标照旧，只在后面追加
    "OTHER_SWIFT_FLAGS=\$(inherited)$swift_prefix_flags"
    "OTHER_CFLAGS=\$(inherited)$c_prefix_flags")
export_cmd=(xcodebuild -exportArchive
    -archivePath "$ARCHIVE"
    -exportPath "$EXPORT_DIR"
    -exportOptionsPlist "$EXPORT_OPTIONS")

# method app-store-connect + destination export = 签成上架用的包、写到本地，不上传。
# manageAppVersionAndBuildNumber=false：别让 Xcode 自己改构建号，构建号以上面传的为准。
write_export_options() {
    cat <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>method</key>
	<string>app-store-connect</string>
	<key>destination</key>
	<string>export</string>
	<key>teamID</key>
	<string>$TEAM_ID</string>
	<key>signingStyle</key>
	<string>automatic</string>
	<key>manageAppVersionAndBuildNumber</key>
	<false/>
	<key>uploadSymbols</key>
	<true/>
	<key>stripSwiftSymbols</key>
	<true/>
</dict>
</plist>
EOF
}

print_cmd() { printf '  '; printf '%q ' "$@"; printf '\n'; }

if [[ $DRY_RUN -eq 1 ]]; then
    echo
    echo "[dry-run] 1. 归档："
    print_cmd "${archive_cmd[@]}"
    echo "          归档里的 App 整个扫一遍，里面还有这台机器的路径（/Users/<用户名>/…）就停，不导出："
    print_cmd bash "$REPO_ROOT/scripts/check-no-build-paths.sh" "$ARCHIVE/Products/Applications"
    echo "[dry-run] 2. 写 ${EXPORT_OPTIONS}："
    # Team ID 不打到终端（会被贴进 issue / 聊天）；真跑时写进的是 git 忽略的产物目录。
    ( TEAM_ID="<DEVELOPMENT_TEAM>"; write_export_options ) | sed 's/^/    /'
    echo "[dry-run] 3. 导出（不上传）："
    print_cmd "${export_cmd[@]}"
    exit 0
fi

if [[ -e "$ARCHIVE" ]]; then
    echo "$ARCHIVE 已经存在。同一个构建号不能传两次；换一个构建号，或者先删掉这个目录。" >&2
    exit 1
fi
mkdir -p "$OUT_DIR"

echo
echo "1/2 归档（日志：$OUT_DIR/archive.log）"
print_cmd "${archive_cmd[@]}"
if ! "${archive_cmd[@]}" >"$OUT_DIR/archive.log" 2>&1; then
    tail -n 40 "$OUT_DIR/archive.log" >&2
    echo "归档失败，完整日志：$OUT_DIR/archive.log" >&2
    exit 1
fi

# ── 包里不能有这台机器的路径。导出之前查归档里的 App（导出只是重新签名、打成 .ipa，内容就是它）：
# 查出来就停，不导出——归档留着好看是哪个文件，但别拿它去 Organizer 上传。
# 不查的：.ipa 里的 Symbols/*.symbols（uploadSymbols 让导出时从 .dSYM 生成的，只交给苹果做崩溃栈符号化，
# 不随 App 装到用户手机上）。带了 prefix-map 之后它里面不再有每个源文件的绝对路径，但还剩几条去不掉的
# （.dSYM 自己的位置、DerivedData 里 SwiftPM 包的源文件）；要一条不剩只能把 uploadSymbols 关掉，那崩溃报告就没符号了。
ARCHIVED_APPS="$ARCHIVE/Products/Applications"
[[ -n "$(find "$ARCHIVED_APPS" -maxdepth 1 -name '*.app' -print -quit 2>/dev/null)" ]] \
    || { echo "归档里没有 App（$ARCHIVED_APPS）" >&2; exit 1; }
if ! bash "$REPO_ROOT/scripts/check-no-build-paths.sh" "$ARCHIVED_APPS"; then
    echo "归档里的 App 带着这台机器的路径，不导出。归档还在（${ARCHIVE}），别上传它。" >&2
    exit 1
fi

write_export_options >"$EXPORT_OPTIONS"
echo "2/2 导出（日志：$OUT_DIR/export.log）"
print_cmd "${export_cmd[@]}"
if ! "${export_cmd[@]}" >"$OUT_DIR/export.log" 2>&1; then
    tail -n 40 "$OUT_DIR/export.log" >&2
    echo "导出失败，完整日志：$OUT_DIR/export.log" >&2
    echo "常见原因：本机没有这个 Team 的发布证书 / 描述文件。归档已经好了，可以直接走下面第 1 条（Organizer）。" >&2
    echo "  open \"$ARCHIVE\"" >&2
    exit 1
fi

IPA="$(find "$EXPORT_DIR" -maxdepth 1 -name '*.ipa' | head -n 1)"
echo
echo "完成，没有上传任何东西。"
echo "  归档：$ARCHIVE"
echo "  包：  ${IPA:-$EXPORT_DIR}"
echo
echo "下一步（手动，二选一）："
echo "  1. Xcode Organizer：open \"$ARCHIVE\"  → 选中这个归档 → Distribute App → App Store Connect → Upload"
echo "  2. Transporter（Mac App Store 免费下载）：登录开发者账号，把 ${IPA:-$EXPORT_DIR/Ahoy.ipa} 拖进去 → Deliver"
echo "传完在 App Store Connect → TestFlight 里等处理完成，回答出口合规问题，再加到内部测试组。"
