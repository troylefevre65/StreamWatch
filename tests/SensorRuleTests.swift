// SPDX-License-Identifier: GPL-3.0-only
// Tests of mac/sensors/SensorRule.swift, with made-up pictures, sounds and readings.
// test_streamwatch.py builds and runs them where there is a Swift compiler. By hand, from the repository root:
//   swiftc mac/sensors/SensorRule.swift tests/SensorRuleTests.swift -o /tmp/sensor-rule-tests && /tmp/sensor-rule-tests
import Foundation

var failures = 0

func expect(_ holds: Bool, _ what: String, line: Int = #line) {
    if !holds {
        failures += 1
        print("line \(line): \(what)")
    }
}

let profileText = """
    {"deviceUID":"dac",
     "camera":{"deviceID":"camera","lock":{"x":0,"y":0,"width":0.1,"height":0.1},
      "minimumBrightness":0.5,"minimumMargin":0.2,"indicators":[
       {"rate":44100,"confidence":0.98,"region":{"x":0.1,"y":0,"width":0.1,"height":0.1}},
       {"rate":96000,"confidence":0.96,"region":{"x":0.2,"y":0,"width":0.1,"height":0.1}}]},
     "microphone":{"deviceID":"microphone","minimumPeak":0.2,"minimumCrestFactor":6,"maximumLatency":0.5}}
    """

func profile(_ text: String = profileText) throws -> SensorProfile {
    try JSONDecoder().decode(SensorProfile.self, from: Data(text.utf8))
}

func testProfile() throws {
    expect(try profile().problem == nil, "a whole profile is valid")
    expect(try profile(#"{"deviceUID":"dac"}"#).problem != nil, "a profile needs a camera or a microphone")
    expect(try profile(profileText.replacingOccurrences(of: "\"dac\"", with: "\"\"")).problem != nil, "it names a DAC")
    expect(try profile(profileText.replacingOccurrences(of: "96000", with: "44100")).problem != nil, "each light has its own rate")
    expect(try profile(profileText.replacingOccurrences(of: "\"x\":0.2", with: "\"x\":0.95")).problem != nil, "a light is inside the picture")
    expect(try profile(profileText.replacingOccurrences(of: "\"maximumLatency\":0.5", with: "\"maximumLatency\":3")).problem != nil,
           "a click belongs to a change for two seconds at most")
}

func testClassifierNeedsLockAndDistinctRate() throws {
    let camera = try profile().camera!
    expect(camera.classify(lockBrightness: 0.4, levels: [0.9, 0.1]) == nil, "no lock light, no rate")
    expect(camera.classify(lockBrightness: 0.9, levels: [0.9, 0.85]) == nil, "two lights alike give no rate")
    expect(camera.classify(lockBrightness: 0.9, levels: [0.4, 0.1]) == nil, "a dim light gives no rate")
    expect(camera.classify(lockBrightness: 0.9, levels: [0.9, 0.2])?.rate == 44_100, "the brightest light is the rate")
    expect(camera.classify(lockBrightness: 0.9, levels: [0.1, 0.8])?.confidence == 0.96, "the confidence is the profile's")
}

/// A dark picture of 200 by 100 points, with unused bytes at the end of each row, and the lights lit that are asked for.
struct Picture {
    static let width = 200, height = 100, bytesPerRow = 1024
    var bytes = [UInt8](repeating: 0, count: bytesPerRow * height)

    init(lit: [Int]) {
        for light in lit {
            for y in 0..<10 { for x in (light * 20)..<(light * 20 + 20) {
                bytes[y * Self.bytesPerRow + x * 4 + 1] = 230
            } }
        }
    }

    func read<Result>(_ body: (Frame) -> Result) -> Result {
        bytes.withUnsafeBufferPointer {
            body(Frame(pixels: $0.baseAddress!, width: Self.width, height: Self.height, bytesPerRow: Self.bytesPerRow))
        }
    }
}

let lock = 0, light44 = 1, light96 = 2

func testBrightnessIsReadFromTheRegion() throws {
    let camera = try profile().camera!
    let picture = Picture(lit: [lock, light96])
    expect(abs(picture.read { $0.brightness(camera.lock) } - 230.0 / 255) < 0.001, "a lit light has its color's strength")
    expect(picture.read { $0.brightness(camera.indicators[0].region) } == 0, "a dark light has none")
}

func testARateIsReportedOnceItHasBeenShown() throws {
    let camera = try profile().camera!
    var reader = LightReader()
    func see(_ lit: [Int], at: TimeInterval) -> Int? { Picture(lit: lit).read { reader.read($0, at: at, profile: camera) }?.rate }
    expect(see([lock, light44], at: 10.0) == nil, "the first frame is not enough")
    expect(!reader.wantsFrame(at: 10.05) && reader.wantsFrame(at: 10.1), "a frame too soon after the last is left out")
    expect(see([lock, light44], at: 10.1) == nil, "a tenth of a second is not enough")
    expect(see([lock, light44], at: 10.2) == 44_100, "two tenths are")
    expect(see([lock, light96], at: 10.3) == nil, "another rate begins again")
    expect(see([lock, light96], at: 10.5) == 96_000, "and is reported in its turn")
    expect(see([light96], at: 10.6) == nil, "without the lock light there is no rate")
    expect(see([lock, light96], at: 10.7) == nil, "and its return begins again")
    expect(see([lock, light96], at: 10.9) == 96_000, "until it has been shown long enough")
    expect(see([lock, light96], at: 11.2) == nil, "a gap in the pictures begins again")
}

func testAClickStandsOutFromItsBuffer() throws {
    let microphone = try profile().microphone!
    func click(_ samples: [Int16]) -> TimeInterval? {
        samples.withUnsafeBytes { microphone.click(in: $0, channels: 2, sampleRate: 48_000) }
    }
    let quiet = (0..<2_048).map { Int16($0 % 3 * 40) }
    var clicked = quiet
    clicked[960] = -16_000
    expect(click(clicked).map { abs($0 - 0.01) < 1e-9 } == true, "a click has its place in the buffer")
    expect(click(quiet) == nil, "a quiet room has no click")
    clicked[960] = 5_000
    expect(click(clicked) == nil, "a faint click does not count")
    expect(click((0..<2_048).map { Int16($0 % 2 == 0 ? 20_000 : -20_000) }) == nil, "loud music without a peak is no click")
    expect(click([]) == nil && click([Int16](repeating: 0, count: 64)) == nil, "nothing and silence hold none")
}

func testTheRule() {
    let change = DACCheck(previousRate: 44_100, rate: 96_000, changedAt: 10)
    func light(_ at: TimeInterval, _ rate: Int = 96_000, _ confidence: Double = 0.98) -> LightReading {
        LightReading(at: at, rate: rate, confidence: confidence)
    }
    func result(_ lights: [LightReading], _ clicks: [TimeInterval] = [], next: TimeInterval = .infinity) -> DACCheck.Result {
        change.result(lights: lights, clicks: clicks, maximumLatency: 0.5, nextChangeAt: next)
    }
    expect(result([light(10.3)]).outcome == .rateConfirmed, "the right light confirms the rate")
    expect(result([light(10.3)], [9.9]).outcome == .transitionVerified, "with a click just before the change too")
    expect(result([light(10.3)], [9.8, 10.1]).click == 10.1, "the click nearest the change is the one kept")
    expect(result([light(10.3)], [9.4, 10.6]).outcome == .rateConfirmed, "a click far from the change is not its own")
    expect(result([], [10.1]).outcome == .incomplete, "a click alone says nothing of the rate")
    expect(result([light(10.3, 96_000, 0.95)]).outcome == .incomplete, "the confidence has to be above 0.95")
    expect(result([light(9.9), light(12.1)]).outcome == .incomplete, "readings before the change and after the window do not count")
    expect(result([light(10.3), light(10.4, 48_000)]).outcome == .failed, "the lights ended on another rate")

    let slow = result([light(10.1, 44_100), light(10.2, 44_100), light(10.6), light(10.7)], [10.4])
    expect(slow.outcome == .transitionVerified && slow.light?.at == 10.6, "the old rate shown at first is not a failure")
    let stuck = result([light(10.1, 44_100), light(11.9, 44_100)])
    expect(stuck.outcome == .failed && stuck.light?.rate == 44_100, "the old rate shown to the end is")

    expect(result([light(10.1, 44_100)], next: 10.5).outcome == .superseded, "a new change ends a check that has not been answered")
    expect(result([light(10.3)], next: 10.5).outcome == .rateConfirmed, "and leaves one that has")
    expect(result([], next: 12.3).outcome == .incomplete, "a change after the window changes nothing")
}

func testOneCheckIsOpenAtATime() {
    var checks = CheckKeeper(maximumLatency: 0.5)
    expect(checks.finished(at: 5) == nil, "without a change there is no check")
    expect(checks.rateChanged(from: 48_000, to: 44_100, at: 6, watching: false) == nil && checks.finished(at: 20) == nil,
           "a change nothing was watching opens none")
    checks.add(click: 20.1)
    expect(checks.rateChanged(from: 44_100, to: 96_000, at: 20, watching: true) == nil, "the first check cuts none short")
    checks.add(light: LightReading(at: 20.4, rate: 96_000, confidence: 0.98))
    expect(checks.finished(at: 22.1) == nil, "a reading can still be on its way as the window ends")
    let first = checks.finished(at: 23)
    expect(first?.outcome == .transitionVerified && first?.check.previousRate == 44_100, "then the check has its result")
    expect(checks.finished(at: 24) == nil, "once")

    _ = checks.rateChanged(from: 96_000, to: 48_000, at: 30, watching: true)
    let cut = checks.rateChanged(from: 48_000, to: 44_100, at: 30.3, watching: true)
    expect(cut?.outcome == .superseded && cut?.check.rate == 48_000, "a second change ends the first check")
    expect(checks.finished(at: 33)?.outcome == .incomplete, "and opens its own")
}

@main struct SensorRuleTests {
    static func main() throws {
        try testProfile()
        try testClassifierNeedsLockAndDistinctRate()
        try testBrightnessIsReadFromTheRegion()
        try testARateIsReportedOnceItHasBeenShown()
        try testAClickStandsOutFromItsBuffer()
        testTheRule()
        testOneCheckIsOpenAtATime()
        if failures > 0 { exit(1) }
        print("sensor rule: all held")
    }
}
