// SPDX-License-Identifier: AGPL-3.0-only
// Renders index.html to numbered PNG frames with the system WebKit (no browser to install).
// Called by render.sh:
//   snap <index.html> <lang: en|zh> <output dir> <fps> <scale> [t1,t2,... seconds, for stills]
// Each frame is window.seek(ms) followed by a WKWebView snapshot, redrawn into an sRGB bitmap of
// exactly 800*scale x 500*scale pixels, so the output does not depend on the display.
import AppKit
import ImageIO
import UniformTypeIdentifiers
import WebKit

let argv = CommandLine.arguments
if argv.count < 6 || Double(argv[4]) == nil || Double(argv[5]) == nil {
    FileHandle.standardError.write("usage: snap <index.html> <en|zh> <out dir> <fps> <scale> [t1,t2,...]\n".data(using: .utf8)!)
    exit(2)
}
let fps: Double = Double(argv[4])!
let scale: Double = Double(argv[5])!
let htmlURL = URL(fileURLWithPath: argv[1])
let lang = argv[2]
let outDir = URL(fileURLWithPath: argv[3], isDirectory: true)
let stills: [Double]? = argv.count > 6 ? argv[6].split(separator: ",").compactMap { Double($0) } : nil
let cssW = 800.0, cssH = 500.0

final class Renderer: NSObject, WKNavigationDelegate {
    let webView: WKWebView
    let window: NSWindow
    var times: [Double] = []          // milliseconds
    var started = false

    override init() {
        let frame = NSRect(x: 0, y: 0, width: cssW * scale, height: cssH * scale)
        webView = WKWebView(frame: frame, configuration: WKWebViewConfiguration())
        webView.pageZoom = scale
        window = NSWindow(contentRect: frame, styleMask: .borderless, backing: .buffered, defer: false)
        window.contentView = webView
        super.init()
        webView.navigationDelegate = self
        var parts = URLComponents(url: htmlURL, resolvingAgainstBaseURL: false)!
        parts.queryItems = [URLQueryItem(name: "lang", value: lang)]
        webView.loadFileURL(parts.url!, allowingReadAccessTo: htmlURL.deletingLastPathComponent())
    }

    func fail(_ message: String) -> Never {
        FileHandle.standardError.write((message + "\n").data(using: .utf8)!)
        exit(1)
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        webView.evaluateJavaScript("window.DURATION") { value, error in
            guard let duration = value as? Double else { self.fail("page did not load: \(String(describing: error))") }
            if let stills { self.times = stills.map { $0 * 1000 } }
            else { self.times = (0..<Int((duration / 1000 * fps).rounded())).map { Double($0) * 1000 / fps } }
            // give web fonts and the first layout a moment before frame 0
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) { self.step(0) }
        }
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) { fail("\(error)") }
    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) { fail("\(error)") }

    func step(_ i: Int) {
        if i >= times.count {
            print("\(lang): \(times.count) frames -> \(outDir.path)")
            exit(0)
        }
        webView.evaluateJavaScript("window.seek(\(times[i])); document.body.offsetHeight") { _, error in
            if let error { self.fail("seek failed: \(error)") }
            let config = WKSnapshotConfiguration()
            config.afterScreenUpdates = true
            self.webView.takeSnapshot(with: config) { image, error in
                guard let image, let cg = image.cgImage(forProposedRect: nil, context: nil, hints: nil) else {
                    self.fail("snapshot failed: \(String(describing: error))")
                }
                let name = stills == nil ? String(format: "%04d.png", i) : String(format: "still-%@-%06.2f.png", lang, self.times[i] / 1000)
                self.write(cg, to: outDir.appendingPathComponent(name))
                self.step(i + 1)
            }
        }
    }

    func write(_ image: CGImage, to url: URL) {
        let w = Int(cssW * scale), h = Int(cssH * scale)
        guard let ctx = CGContext(data: nil, width: w, height: h, bitsPerComponent: 8, bytesPerRow: 0,
                                  space: CGColorSpace(name: CGColorSpace.sRGB)!,
                                  bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue) else { fail("no bitmap context") }
        ctx.interpolationQuality = .high
        ctx.draw(image, in: CGRect(x: 0, y: 0, width: w, height: h))
        guard let out = ctx.makeImage(),
              let dest = CGImageDestinationCreateWithURL(url as CFURL, UTType.png.identifier as CFString, 1, nil) else { fail("cannot write \(url.path)") }
        CGImageDestinationAddImage(dest, out, nil)
        if !CGImageDestinationFinalize(dest) { fail("cannot write \(url.path)") }
    }
}

try? FileManager.default.createDirectory(at: outDir, withIntermediateDirectories: true)
let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let renderer = Renderer()
app.run()
