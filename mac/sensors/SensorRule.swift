// SPDX-License-Identifier: GPL-3.0-only
// What counts as evidence from the DAC itself: the profile of one DAC, the reading of one camera frame and of one
// stretch of sound, and the judgment of one change of rate. It came from RateCue, which carried it as hardware
// verification up to 0.9.5. Foundation only, so its tests need no camera, no microphone and no Mac.
import Foundation

struct SensorProfile: Decodable {
    /// A part of the camera's picture, in fractions of its width and height from the top left.
    struct Region: Decodable {
        let x: Double
        let y: Double
        let width: Double
        let height: Double

        var isValid: Bool {
            x >= 0 && y >= 0 && width > 0 && height > 0 && x + width <= 1 && y + height <= 1
        }
    }

    /// A phone on a USB cable whose camera app serves its pictures.
    struct Phone: Decodable {
        /// Where Android's adb is on this Mac.
        let adb: String
        /// The port and the path of the app's stream, on the phone.
        let port: Int
        let path: String

        var isValid: Bool {
            adb.hasPrefix("/") && (1...65_535).contains(port) && path.hasPrefix("/")
                && path.utf8.allSatisfy { $0 > 0x20 && $0 < 0x7F }
        }
    }

    struct Camera: Decodable {
        struct Indicator: Decodable {
            let rate: Int
            /// The rate's own light, or `regions` for a DAC that shows a rate by several lights together.
            let region: Region?
            let regions: [Region]?
            let confidence: Double

            var lights: [Region] { regions ?? region.map { [$0] } ?? [] }

            var isValid: Bool {
                rate > 0 && (region == nil) != (regions == nil) && (1...4).contains(lights.count)
                    && lights.allSatisfy(\.isValid) && (0...1).contains(confidence)
            }
        }

        /// A camera macOS knows, or a phone: one of the two.
        let deviceID: String?
        let phone: Phone?
        /// The light that says the DAC has locked, if it has one of its own.
        let lock: Region?
        let indicators: [Indicator]
        let minimumBrightness: Double
        let minimumMargin: Double

        var isValid: Bool {
            (deviceID == nil) != (phone == nil) && deviceID?.isEmpty != true && phone?.isValid != false
                && lock?.isValid != false && indicators.count >= 2 && indicators.count <= 16
                && Set(indicators.map(\.rate)).count == indicators.count && indicators.allSatisfy(\.isValid)
                && (0...1).contains(minimumBrightness) && minimumMargin > 0 && minimumMargin <= 1
        }

        /// The rate the lights show: the lock light is lit, where there is one, one rate's lights are lit, and no other
        /// rate's come near them. The level of a rate is that of its darkest light.
        func classify(lockBrightness: Double?, levels: [Double]) -> Indicator? {
            guard lockBrightness ?? 1 >= minimumBrightness, levels.count == indicators.count else { return nil }
            let best = levels.indices.sorted { levels[$0] > levels[$1] }
            guard best.count >= 2, levels[best[0]] >= minimumBrightness,
                  levels[best[0]] - levels[best[1]] >= minimumMargin else { return nil }
            return indicators[best[0]]
        }
    }

    struct Microphone: Decodable {
        let deviceID: String
        let minimumPeak: Double
        let minimumCrestFactor: Double
        let maximumLatency: TimeInterval

        var isValid: Bool {
            !deviceID.isEmpty && minimumPeak > 0 && minimumPeak <= 1
                && minimumCrestFactor.isFinite && minimumCrestFactor > 1
                && maximumLatency > 0 && maximumLatency <= 2
        }
    }

    let deviceUID: String
    let camera: Camera?
    let microphone: Microphone?

    /// What keeps the profile from being used, for the person who wrote it.
    var problem: String? {
        if deviceUID.isEmpty { return "deviceUID is empty" }
        if camera == nil && microphone == nil { return "it names neither a camera nor a microphone" }
        if camera?.isValid == false { return "a value of its camera part is out of range" }
        if microphone?.isValid == false { return "a value of its microphone part is out of range" }
        return nil
    }

    static func load(_ path: String) throws -> SensorProfile {
        let profile = try JSONDecoder().decode(SensorProfile.self, from: Data(contentsOf: URL(fileURLWithPath: path)))
        if let problem = profile.problem { throw SensorError("The profile cannot be used: \(problem).") }
        return profile
    }
}

struct SensorError: Error, CustomStringConvertible {
    let description: String
    init(_ description: String) { self.description = description }
}

/// A rate shown by the DAC's lights. Times are on the system's uptime clock.
struct LightReading {
    let at: TimeInterval
    let rate: Int
    let confidence: Double
}

/// One picture as the camera delivers it: four bytes a pixel, blue, green, red and one that is not used.
struct Frame {
    let pixels: UnsafePointer<UInt8>
    let width: Int
    let height: Int
    let bytesPerRow: Int

    /// The mean of each point's strongest color over a grid in the region, from 0 to 1.
    func brightness(_ region: SensorProfile.Region) -> Double {
        let left = Int(region.x * Double(width))
        let right = min(width, max(left + 1, Int((region.x + region.width) * Double(width))))
        let top = Int(region.y * Double(height))
        let bottom = min(height, max(top + 1, Int((region.y + region.height) * Double(height))))
        let stepX = max(1, (right - left) / 12)
        let stepY = max(1, (bottom - top) / 12)
        var sum = 0
        var count = 0
        for y in stride(from: top, to: bottom, by: stepY) {
            for x in stride(from: left, to: right, by: stepX) {
                let point = pixels + y * bytesPerRow + x * 4
                sum += Int(max(point[0], point[1], point[2]))
                count += 1
            }
        }
        return count == 0 ? 0 : Double(sum) / (255 * Double(count))
    }

    /// How bright the darkest of a rate's lights is.
    func level(_ indicator: SensorProfile.Camera.Indicator) -> Double {
        indicator.lights.map(brightness).min() ?? 0
    }
}

/// Takes the pictures out of an MJPEG stream as it arrives: the answer's head, then for each picture a head with its
/// length, and the picture.
struct PictureStream {
    static let largestHead = 8_192
    static let largestPicture = 8_000_000

    private var bytes = Data()
    private var answered = false
    private var length: Int?
    /// The answer in chunks, as some apps send it whatever they are asked: nil when it is not.
    private var chunks: Chunks?

    mutating func add(_ new: Data) throws -> [Data] {
        if let open = try chunks?.add(new) { bytes.append(open) } else { bytes.append(new) }
        var pictures: [Data] = []
        while true {
            if let length {
                guard bytes.count >= length else { return pictures }
                pictures.append(Data(bytes.prefix(length)))
                bytes = Data(bytes.dropFirst(length))
                self.length = nil
            }
            // Blank lines can stand between a picture and the next head.
            bytes = Data(bytes.drop { $0 == 13 || $0 == 10 })
            guard let end = bytes.range(of: Data("\r\n\r\n".utf8)) else {
                if bytes.count > Self.largestHead { throw SensorError("the phone's answer is not a stream of pictures") }
                return pictures
            }
            let head = String(decoding: bytes[..<end.lowerBound], as: UTF8.self).lowercased().components(separatedBy: "\r\n")
            bytes = Data(bytes[end.upperBound...])
            func value(_ name: String) -> String? {
                head.first { $0.hasPrefix(name + ":") }.map { $0.dropFirst(name.count + 1).trimmingCharacters(in: .whitespaces) }
            }
            if answered {
                guard let count = value("content-length").flatMap({ Int($0) }), (1...Self.largestPicture).contains(count) else {
                    throw SensorError("the phone's stream does not give the length of each picture")
                }
                length = count
            } else {
                let status = head[0].split(separator: " ")
                guard status.count >= 2, status[0].hasPrefix("http/"), status[1] == "200",
                      value("content-type")?.hasPrefix("multipart/") == true else {
                    throw SensorError("the phone's answer is not a stream of pictures")
                }
                answered = true
                if value("transfer-encoding") == "chunked" {
                    chunks = Chunks()
                    bytes = try chunks?.add(bytes) ?? Data()
                }
            }
        }
    }

    /// Takes HTTP's chunks apart: a line with a length in hexadecimal, that many bytes, and a line's end.
    private struct Chunks {
        private var bytes = Data()
        private var left = 0

        mutating func add(_ new: Data) throws -> Data {
            bytes.append(new)
            var open = Data()
            while !bytes.isEmpty {
                if left > 0 {
                    let part = bytes.prefix(left)
                    left -= part.count
                    open.append(part)
                    bytes = Data(bytes.dropFirst(part.count))
                    continue
                }
                // The end of the chunk before stands in front of the next length.
                let start = bytes.first == 13 ? 2 : 0
                guard let end = bytes.dropFirst(start).firstIndex(of: 10) else {
                    if bytes.count > 100 { throw SensorError("the phone's answer is not a stream of pictures") }
                    break
                }
                let line = String(decoding: bytes[start..<end], as: UTF8.self).prefix { $0.isHexDigit }
                guard let count = Int(line, radix: 16), count > 0 else { throw SensorError("the phone ended its stream") }
                left = count
                bytes = Data(bytes.dropFirst(end + 1))
            }
            return open
        }
    }
}

/// Follows the lights from frame to frame. A rate is reported once it has been shown for 0.16 s, over frames no
/// more than 0.25 s apart.
struct LightReader {
    private var rate: Int?
    private var since: TimeInterval = 0
    private var lastFrame: TimeInterval = 0

    /// Twelve frames a second are enough, so the others are not read.
    func wantsFrame(at: TimeInterval) -> Bool { at - lastFrame >= 0.08 }

    mutating func read(_ frame: Frame, at: TimeInterval, profile: SensorProfile.Camera) -> LightReading? {
        if at - lastFrame > 0.25 { rate = nil }
        lastFrame = at
        guard let match = profile.classify(lockBrightness: profile.lock.map(frame.brightness),
                                           levels: profile.indicators.map(frame.level)) else {
            rate = nil
            return nil
        }
        if rate != match.rate {
            rate = match.rate
            since = at
            return nil
        }
        return at - since >= 0.16 ? LightReading(at: at, rate: match.rate, confidence: match.confidence) : nil
    }
}

extension SensorProfile.Microphone {
    /// How far into a buffer of 16-bit interleaved samples a click lies, if the buffer holds one: a peak that is
    /// loud enough, and that stands out enough from the rest of the buffer.
    func click(in samples: UnsafeRawBufferPointer, channels: Int, sampleRate: Double) -> TimeInterval? {
        guard samples.count >= 2, channels > 0, sampleRate > 0 else { return nil }
        var peak = 0.0
        var peakIndex = 0
        var energy = 0.0
        for offset in stride(from: 0, to: samples.count - 1, by: 2) {
            let value = abs(Double(samples.loadUnaligned(fromByteOffset: offset, as: Int16.self))) / 32768
            if value > peak {
                peak = value
                peakIndex = offset / 2
            }
            energy += value * value
        }
        let rms = (energy / Double(samples.count / 2)).squareRoot()
        guard peak >= minimumPeak, rms > 0, peak / rms >= minimumCrestFactor else { return nil }
        return Double(peakIndex / channels) / sampleRate
    }
}

/// One change of the DAC's rate, as Core Audio reported it, held against what the DAC itself showed.
struct DACCheck {
    enum Outcome: String {
        /// The lights came to the new rate, and the relay clicked with the change.
        case transitionVerified = "transition_verified"
        /// The lights came to the new rate.
        case rateConfirmed = "dac_rate_confirmed"
        /// The lights ended on another rate.
        case failed
        /// The lights gave no reading that counts.
        case incomplete
        /// The rate changed again before the lights had shown this one.
        case superseded
    }

    struct Result {
        let check: DACCheck
        let outcome: Outcome
        /// The first reading of the rate the lights ended on.
        let light: LightReading?
        let click: TimeInterval?
    }

    /// How long the DAC has to show the rate. The first one tried, a Schiit Yggdrasil seen through a phone, took 1.0
    /// to 1.7 seconds, the pictures' way to the Mac and the 0.16 seconds of a reading included.
    static let window: TimeInterval = 3

    let previousRate: Int
    let rate: Int
    let changedAt: TimeInterval

    /// RateCue failed a check on any reading of another rate. It judged from the moment it had read its own write
    /// back. Here the check begins as Core Audio reports the change, and the lights can go on showing the old rate
    /// until the DAC has locked again, so the rate they end on decides.
    func result(lights: [LightReading], clicks: [TimeInterval], maximumLatency: TimeInterval?,
                nextChangeAt: TimeInterval = .infinity) -> Result {
        let cutShort = nextChangeAt < changedAt + Self.window
        let end = cutShort ? nextChangeAt : changedAt + Self.window
        let click = clicks.filter { $0 <= end && abs($0 - changedAt) <= maximumLatency ?? 0 }
            .min { abs($0 - changedAt) < abs($1 - changedAt) }
        let counted = lights.filter { $0.at >= changedAt && $0.at <= end && $0.confidence > 0.95 && $0.confidence <= 1 }
        guard let last = counted.last else {
            return Result(check: self, outcome: cutShort ? .superseded : .incomplete, light: nil, click: click)
        }
        let outcome: Outcome = if last.rate == rate { click == nil ? .rateConfirmed : .transitionVerified }
            else { cutShort ? .superseded : .failed }
        let first = counted[(counted.lastIndex { $0.rate != last.rate } ?? -1) + 1]
        return Result(check: self, outcome: outcome, light: first, click: click)
    }
}

/// The readings of the last seconds, and the check that is open. One is open at a time.
struct CheckKeeper {
    /// How late a reading can still come in: the age of the oldest sample taken, and some room.
    static let lateness: TimeInterval = 0.6

    let maximumLatency: TimeInterval?
    private var lights: [LightReading] = []
    private var clicks: [TimeInterval] = []
    private var open: DACCheck?

    init(maximumLatency: TimeInterval?) { self.maximumLatency = maximumLatency }

    mutating func add(light: LightReading) {
        lights.removeAll { $0.at < light.at - 10 }
        lights.append(light)
    }

    mutating func add(click: TimeInterval) {
        clicks.removeAll { $0 < click - 10 }
        clicks.append(click)
    }

    /// Opens a check, or none for a change nothing was watching. Gives the result of a check the change cut short.
    mutating func rateChanged(from previousRate: Int, to rate: Int, at: TimeInterval, watching: Bool) -> DACCheck.Result? {
        defer { open = watching ? DACCheck(previousRate: previousRate, rate: rate, changedAt: at) : nil }
        return open?.result(lights: lights, clicks: clicks, maximumLatency: maximumLatency, nextChangeAt: at)
    }

    /// Gives the result of the open check once its time is up.
    mutating func finished(at now: TimeInterval) -> DACCheck.Result? {
        guard let check = open, now >= check.changedAt + DACCheck.window + Self.lateness else { return nil }
        open = nil
        return check.result(lights: lights, clicks: clicks, maximumLatency: maximumLatency)
    }
}
