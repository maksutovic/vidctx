import Foundation
import Vision

struct Line: Encodable {
    let text: String
    let confidence: Float
    let bounds: [CGFloat]
}

while let path = readLine() {
    try autoreleasepool {
        let request = VNRecognizeTextRequest()
        request.recognitionLevel = .accurate
        request.usesLanguageCorrection = false
        try VNImageRequestHandler(url: URL(fileURLWithPath: path)).perform([request])
        let lines = (request.results ?? []).compactMap { observation -> Line? in
            guard let result = observation.topCandidates(1).first else { return nil }
            let box = observation.boundingBox
            return Line(text: result.string, confidence: result.confidence,
                        bounds: [box.minX, box.minY, box.width, box.height])
        }
        print(String(decoding: try JSONEncoder().encode(lines), as: UTF8.self))
    }
}
