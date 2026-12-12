// SPDX-License-Identifier: AGPL-3.0-only
// Renders one page of the Ahoy window to a PNG with the system WebKit (no browser to install).
// Adapted from assets/demo/src/snap.swift. Called by ui_preview.py:
//   snap <url> <out.png> <css width> <css height> <scale> [steps.js]
// Waits until the page sets window.__ahoyReady, then takes a WKWebView snapshot and redraws it into
// an sRGB bitmap of exactly width*scale x height*scale pixels. With steps.js (for trying the page
// by hand-written clicks), that script runs first and the snapshot waits for window.__stepsDone;
// window.__stepsResult, if the script sets it, is printed as one line of JSON.
import AppKit
import ImageIO
import UniformTypeIdentifiers
import WebKit

let argv = CommandLine.arguments
if argv.count < 6 || argv.count > 7 || URL(string: argv[1]) == nil || Double(argv[3]) == nil || Double(argv[4]) == nil || Double(argv[5]) == nil {
    FileHandle.standardError.write("usage: snap <url> <out.png> <width> <height> <scale> [steps.js]\n".data(using: .utf8)!)
    exit(2)
}
let pageURL: URL = URL(string: argv[1])!
let cssW: Double = Double(argv[3])!
let cssH: Double = Double(argv[4])!
let scale: Double = Double(argv[5])!
let outURL = URL(fileURLWithPath: argv[2])
let steps: String? = argv.count == 7 ? try? String(contentsOfFile: argv[6], encoding: .utf8) : nil

final class Renderer: NSObject, WKNavigationDelegate {
    let webView: WKWebView
    let window: NSWindow
    var tries = 0
    var ranSteps = false

    override init() {
        let frame = NSRect(x: 0, y: 0, width: cssW * scale, height: cssH * scale)
        webView = WKWebView(frame: frame, configuration: WKWebViewConfiguration())
        webView.pageZoom = scale
        window = NSWindow(contentRect: frame, styleMask: .borderless, backing: .buffered, defer: false)
        window.contentView = webView
        super.init()
        webView.navigationDelegate = self
        webView.load(URLRequest(url: pageURL))
    }

    func fail(_ message: String) -> Never {
        FileHandle.standardError.write((message + "\n").data(using: .utf8)!)
        exit(1)
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) { poll() }
    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) { fail("\(error)") }
    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) { fail("\(error)") }

    func poll() {
        tries += 1
        if tries > 1800 { fail("the page never became ready") }
        let flag = ranSteps ? "window.__stepsDone === true" : "window.__ahoyReady === true"
        webView.evaluateJavaScript(flag) { value, _ in
            if (value as? Bool) == true {
                if let steps, !self.ranSteps {
                    self.ranSteps = true
                    self.webView.evaluateJavaScript(steps) { _, _ in self.poll() }
                    return
                }
                if self.ranSteps {
                    // What the steps found out, for the caller to check: window.__stepsResult as JSON.
                    self.webView.evaluateJavaScript("JSON.stringify(window.__stepsResult === undefined ? null : window.__stepsResult)") { result, _ in
                        if let text = result as? String { print(text) }
                        DispatchQueue.main.asyncAfter(deadline: .now() + 0.4) { self.snap() }
                    }
                    return
                }
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.4) { self.snap() }
            } else {
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.1) { self.poll() }
            }
        }
    }

    func snap() {
        let config = WKSnapshotConfiguration()
        config.afterScreenUpdates = true
        webView.takeSnapshot(with: config) { image, error in
            guard let image, let cg = image.cgImage(forProposedRect: nil, context: nil, hints: nil) else {
                self.fail("snapshot failed: \(String(describing: error))")
            }
            let w = Int(cssW * scale), h = Int(cssH * scale)
            guard let ctx = CGContext(data: nil, width: w, height: h, bitsPerComponent: 8, bytesPerRow: 0,
                                      space: CGColorSpace(name: CGColorSpace.sRGB)!,
                                      bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue) else { self.fail("no bitmap context") }
            ctx.interpolationQuality = .high
            ctx.draw(cg, in: CGRect(x: 0, y: 0, width: w, height: h))
            guard let out = ctx.makeImage(),
                  let dest = CGImageDestinationCreateWithURL(outURL as CFURL, UTType.png.identifier as CFString, 1, nil) else {
                self.fail("cannot write \(outURL.path)")
            }
            CGImageDestinationAddImage(dest, out, nil)
            if !CGImageDestinationFinalize(dest) { self.fail("cannot write \(outURL.path)") }
            exit(0)
        }
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let renderer = Renderer()
app.run()
