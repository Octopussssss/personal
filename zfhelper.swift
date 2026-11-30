// zfhelper —— zfcheck.py 用到的 macOS 小工具，只依赖系统自带框架。
//
//   zfhelper windows                 列出所有窗口（JSON），用来找 Citrix 窗口
//   zfhelper ocr <图片> [语言,语言]   用 Vision 识别图片里的文字（JSON）
//   zfhelper crop <原图> <输出> x y w h   按比例裁剪（左上角原点）
//
// 编译（zfcheck.py 会自动做）：swiftc -O zfhelper.swift -o bin/zfhelper

import Foundation
import Vision
import ImageIO
import CoreGraphics

func emit(_ obj: Any) {
    do {
        let data = try JSONSerialization.data(withJSONObject: obj, options: [])
        FileHandle.standardOutput.write(data)
        FileHandle.standardOutput.write("\n".data(using: .utf8)!)
    } catch {
        fail("JSON 输出失败: \(error)", code: 9)
    }
}

func fail(_ msg: String, code: Int32) -> Never {
    FileHandle.standardError.write((msg + "\n").data(using: .utf8)!)
    exit(code)
}

func num(_ v: Any?) -> Double {
    if let n = v as? NSNumber { return n.doubleValue }
    if let d = v as? Double { return d }
    return 0
}

func listWindows() {
    let opts: CGWindowListOption = [.optionAll, .excludeDesktopElements]
    guard let info = CGWindowListCopyWindowInfo(opts, kCGNullWindowID) as? [[String: Any]] else {
        emit([Any]())
        return
    }
    var out: [[String: Any]] = []
    for w in info {
        let b = w[kCGWindowBounds as String] as? [String: Any] ?? [:]
        out.append([
            "id": Int(num(w[kCGWindowNumber as String])),
            "owner": w[kCGWindowOwnerName as String] as? String ?? "",
            "name": w[kCGWindowName as String] as? String ?? "",
            "layer": Int(num(w[kCGWindowLayer as String])),
            "onscreen": (w[kCGWindowIsOnscreen as String] as? Bool) ?? false,
            "x": num(b["X"]), "y": num(b["Y"]),
            "w": num(b["Width"]), "h": num(b["Height"]),
        ])
    }
    emit(out)
}

func loadImage(_ path: String) -> CGImage {
    let url = URL(fileURLWithPath: path)
    guard let src = CGImageSourceCreateWithURL(url as CFURL, nil),
          let img = CGImageSourceCreateImageAtIndex(src, 0, nil) else {
        fail("读不了图片: \(path)", code: 2)
    }
    return img
}

// 按比例裁剪（左上角原点，0~1），存成 PNG
func crop(src: String, dst: String, x: Double, y: Double, w: Double, h: Double) {
    let img = loadImage(src)
    let W = Double(img.width), H = Double(img.height)
    let rect = CGRect(x: (x * W).rounded(), y: (y * H).rounded(),
                      width: (w * W).rounded(), height: (h * H).rounded())
        .intersection(CGRect(x: 0, y: 0, width: W, height: H))
    guard !rect.isEmpty, let c = img.cropping(to: rect) else {
        fail("裁剪区域无效", code: 4)
    }
    guard let d = CGImageDestinationCreateWithURL(URL(fileURLWithPath: dst) as CFURL,
                                                  "public.png" as CFString, 1, nil) else {
        fail("写不了图片: \(dst)", code: 5)
    }
    CGImageDestinationAddImage(d, c, nil)
    if !CGImageDestinationFinalize(d) {
        fail("保存图片失败: \(dst)", code: 5)
    }
    emit(["width": c.width, "height": c.height])
}

func ocr(path: String, langs: [String]) {
    let img = loadImage(path)
    let req = VNRecognizeTextRequest()
    req.recognitionLevel = .accurate
    req.usesLanguageCorrection = false
    req.recognitionLanguages = langs
    let handler = VNImageRequestHandler(cgImage: img, options: [:])
    do {
        try handler.perform([req])
    } catch {
        fail("OCR 失败: \(error)", code: 3)
    }
    var lines: [[String: Any]] = []
    for o in req.results ?? [] {
        guard let c = o.topCandidates(1).first else { continue }
        let bb = o.boundingBox  // 归一化坐标，原点在左下角
        lines.append([
            "text": c.string,
            "conf": Double(c.confidence),
            "x": Double(bb.minX),
            "y": Double(1.0 - bb.maxY),  // 换成左上角原点
            "w": Double(bb.width),
            "h": Double(bb.height),
        ])
    }
    emit(["width": img.width, "height": img.height, "lines": lines])
}

let args = CommandLine.arguments
guard args.count >= 2 else {
    fail("用法: zfhelper windows | zfhelper ocr <图片> [zh-Hans,en-US]", code: 1)
}
switch args[1] {
case "windows":
    listWindows()
case "ocr":
    guard args.count >= 3 else { fail("缺少图片路径", code: 1) }
    let langs = args.count >= 4 ? args[3].split(separator: ",").map(String.init) : ["zh-Hans", "en-US"]
    ocr(path: args[2], langs: langs)
case "crop":
    guard args.count >= 8, let x = Double(args[4]), let y = Double(args[5]),
          let w = Double(args[6]), let h = Double(args[7]) else {
        fail("用法: zfhelper crop <原图> <输出> x y w h", code: 1)
    }
    crop(src: args[2], dst: args[3], x: x, y: y, w: w, h: h)
default:
    fail("未知命令: \(args[1])", code: 1)
}
