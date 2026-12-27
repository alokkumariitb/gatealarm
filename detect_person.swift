// Person detector using Apple's built-in Vision framework. Runs entirely on this Mac.
// Reads one image path per line; prints a JSON list of people: [confidence, x, y, width, height]
// with x, y, width, height as fractions of the picture, measured from the top left.
import CoreImage
import Foundation
import ImageIO
import Vision

// The whole picture, then closer looks at the gate and walls: people there are small, and in
// poor light Vision misses them unless they fill more of the view. In pixels of a 1920x1080
// picture, from the top left. Like the watch zone, these fit the camera's present view.
let views: [CGRect] = [
    CGRect(x: 0, y: 0, width: 1920, height: 1080),
    CGRect(x: 620, y: 0, width: 640, height: 640),     // small gate door
    CGRect(x: 900, y: 40, width: 640, height: 640),    // rest of the gate
    CGRect(x: 220, y: 80, width: 700, height: 700),    // left wall
    CGRect(x: 1220, y: 160, width: 720 - 20, height: 700),  // right wall
].map { CGRect(x: $0.minX / 1920, y: $0.minY / 1080, width: $0.width / 1920, height: $0.height / 1080) }

struct Found { let confidence: Float; let box: CGRect }

// Two boxes are the same person if most of the smaller one lies inside the other
func samePerson(_ a: CGRect, _ b: CGRect) -> Bool {
    let shared = a.intersection(b)
    if shared.isNull { return false }
    return shared.width * shared.height > 0.6 * min(a.width * a.height, b.width * b.height)
}

// Every view is also tried in greyscale with more contrast, which finds many more people
// when a lamp glares into the camera at night
let context = CIContext(options: [.workingColorSpace: NSNull(), .cacheIntermediates: false])  // adjust the stored values as they are

func clearer(_ picture: CGImage) -> CGImage? {
    let grey = CIImage(cgImage: picture)
        .applyingFilter("CIColorControls", parameters: [kCIInputSaturationKey: 0, kCIInputContrastKey: 1.3])
    return context.createCGImage(grey, from: CGRect(x: 0, y: 0, width: picture.width, height: picture.height))
}

// Looking for people is the costly part, so it is skipped while nothing moves and nobody was
// there last time. A full look still happens every few seconds in case someone is standing still.
var lastThumbnail: [UInt8] = []
var lastFound = false
var lastLook = Date.distantPast

func thumbnail(_ picture: CGImage) -> [UInt8] {
    var pixels = [UInt8](repeating: 0, count: 160 * 90)
    pixels.withUnsafeMutableBytes { buffer in
        CGContext(data: buffer.baseAddress, width: 160, height: 90, bitsPerComponent: 8, bytesPerRow: 160,
                  space: CGColorSpaceCreateDeviceGray(), bitmapInfo: CGImageAlphaInfo.none.rawValue)?
            .draw(picture, in: CGRect(x: 0, y: 0, width: 160, height: 90))
    }
    return pixels
}

func moved(_ now: [UInt8]) -> Bool {
    if lastThumbnail.count != now.count { return true }
    let changed = zip(now, lastThumbnail).filter { abs(Int($0.0) - Int($0.1)) > 8 }.count
    return changed > 6  // of 14400: the clock in the corner changes fewer, a person far more
}

func look(at path: String) {
    do {
        guard let source = CGImageSourceCreateWithURL(URL(fileURLWithPath: path) as CFURL, nil),
              let picture = CGImageSourceCreateImageAtIndex(source, 0, nil) else {
            print("error cannot read the picture")
            return
        }
        let small = thumbnail(picture)
        if !lastFound && !moved(small) && Date().timeIntervalSince(lastLook) < 3 {
            print("[]")
            return
        }
        lastThumbnail = small
        lastLook = Date()
        var people: [Found] = []
        for view in views {
            let pixels = CGRect(x: view.minX * CGFloat(picture.width), y: view.minY * CGFloat(picture.height),
                                width: view.width * CGFloat(picture.width), height: view.height * CGFloat(picture.height))
            guard let part = picture.cropping(to: pixels) else { continue }
            for version in [part, clearer(part)].compactMap({ $0 }) {
                let request = VNDetectHumanRectanglesRequest()
                request.upperBodyOnly = false  // whole person, not only head and shoulders
                try VNImageRequestHandler(cgImage: version).perform([request])
                for person in request.results ?? [] {
                    let inner = person.boundingBox  // fractions of the view, from its bottom left
                    // A person cut off by the edge of a close view would seem to stand in the wrong
                    // place, so leave those to the view that holds all of them.
                    if (inner.minY < 0.02 && view.maxY < 0.99) || (inner.minX < 0.02 && view.minX > 0.01)
                        || (inner.maxX > 0.98 && view.maxX < 0.99) { continue }
                    let box = CGRect(x: view.minX + inner.minX * view.width,
                                     y: view.minY + (1 - inner.maxY) * view.height,
                                     width: inner.width * view.width, height: inner.height * view.height)
                    people.append(Found(confidence: person.confidence, box: box))
                }
            }
        }
        var kept: [Found] = []
        for person in people.sorted(by: { $0.confidence > $1.confidence })
        where !kept.contains(where: { samePerson($0.box, person.box) }) {
            kept.append(person)
        }
        let list = kept.map { String(format: "[%.3f,%.4f,%.4f,%.4f,%.4f]", $0.confidence,
                                     $0.box.minX, $0.box.minY, $0.box.width, $0.box.height) }
        lastFound = !kept.isEmpty
        print("[\(list.joined(separator: ","))]")
    } catch {
        print("error \(error.localizedDescription)")
    }
}

setbuf(stdout, nil)
while let path = readLine() {
    autoreleasepool { look(at: path) }  // without this, every picture's memory is kept for ever
}
