// swift-tools-version:5.9
// SPDX-License-Identifier: AGPL-3.0-only
//
// speech2agent-iroh：Mac 上常驻的 iroh 桥（2026-10-30，`docs/2026-10-30-远程连接iroh.md`）。
// 手机经 iroh（打洞直连，打不通走中继）连进来，每条 bi-stream 原样接到本机 WS 网关。
//
// 为什么是一个独立的 SwiftPM 包、不进 Speech2Agent.xcodeproj：
// - 它是 LaunchAgent 跑的命令行守护进程，和网关一样不挂在 App 窗口上；
// - iroh-ffi 要求 macOS 14.5，Mac App 的部署目标是 14.0，不想为一个桥把 App 抬上去；
// - `swift build -c release` 一条命令出二进制，install-launchagents.sh 直接用。
import PackageDescription

let package = Package(
    name: "IrohBridge",
    platforms: [.macOS("14.5")],
    products: [
        .executable(name: "speech2agent-iroh", targets: ["IrohBridge"]),
    ],
    dependencies: [
        // 和 iOS App（apps/Speech2Agent/project.yml）钉同一个版本。预编译 xcframework，不用装 Rust。
        .package(url: "https://github.com/n0-computer/iroh-ffi.git", exact: "1.2.0"),
    ],
    targets: [
        // 纯逻辑：读 .env、挑网关地址、校验中继地址、状态 JSON。不依赖 iroh，单测直接测。
        .target(name: "IrohBridgeCore"),
        .executableTarget(
            name: "IrohBridge",
            dependencies: ["IrohBridgeCore", .product(name: "IrohLib", package: "iroh-ffi")]
        ),
        .testTarget(name: "IrohBridgeCoreTests", dependencies: ["IrohBridgeCore"]),
    ]
)
