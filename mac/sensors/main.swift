// SPDX-License-Identifier: GPL-3.0-only
// StreamWatch Sensors: the optional program that watches a DAC's lights and listens for its relay.
// mac/install-sensors.sh builds it and runs it as a LaunchAgent.
import Foundation

func list(_ title: String, _ devices: [(name: String, uid: String)]) {
    print("\(title):")
    for device in devices { print("  \(device.name)\n    \(device.uid)") }
    if devices.isEmpty { print("  none") }
}

/// What a phone's camera sees of the profile's lights, once a second for ten seconds. Nothing is recorded.
func look(_ profile: SensorProfile) throws {
    guard let camera = profile.camera, let phone = camera.phone else {
        throw SensorError("The profile names no phone. Only a phone's camera can be looked through so far.")
    }
    var last: TimeInterval = 0
    var read = "no rate"
    let capture = PhoneCapture(camera, phone: phone, handler: { capture, event in
        switch event {
        case let .light(reading): read = "\(reading.rate) Hz"
        case let .unavailable(problem):
            complain(problem)
            capture.stop()
            DispatchQueue.main.asyncAfter(deadline: .now() + 1) { exit(1) }
        default: break
        }
    }, onFrame: { frame, at in
        guard at - last >= 1 else { return }
        last = at
        let levels = camera.indicators.map { "\($0.rate): " + $0.lights.map { String(format: "%.2f", frame.brightness($0)) }.joined(separator: "+") }
        print("\(read)   \(levels.joined(separator: "  "))   (\(frame.width) x \(frame.height))")
        read = "no rate"
    })
    capture.start()
    Timer.scheduledTimer(withTimeInterval: 10, repeats: false) { _ in
        capture.stop()
        DispatchQueue.main.asyncAfter(deadline: .now() + 1) { exit(0) }
    }
    RunLoop.main.run()
}

let arguments = Array(CommandLine.arguments.dropFirst())
do {
    switch (arguments.first, arguments.count) {
    case ("devices", 1):
        list("Output devices, for deviceUID", AudioDevice.outputs())
        list("Connected cameras, for camera.deviceID", HardwareCapture.devices(for: .video).map { ($0.localizedName, $0.uniqueID) })
        list("Microphones, for microphone.deviceID", HardwareCapture.devices(for: .audio).map { ($0.localizedName, $0.uniqueID) })
    case ("check", 2):
        _ = try SensorProfile.load(arguments[1])
        print("The profile is valid.")
    case ("look", 2):
        try look(SensorProfile.load(arguments[1]))
    case ("watch", 3):
        let watcher = Watcher(profile: try SensorProfile.load(arguments[1]), store: try Store(path: arguments[2]))
        watcher.look()
        // The timer keeps the watcher.
        let timer = Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { _ in watcher.look() }
        // A phone's port on this Mac is adb's, and outlives this program unless it is given back.
        let signals = [SIGTERM, SIGINT].map { number in
            signal(number, SIG_IGN)
            let source = DispatchSource.makeSignalSource(signal: number, queue: .main)
            source.setEventHandler {
                timer.invalidate()
                watcher.stopSensors()
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) { exit(0) }
            }
            source.resume()
            return source
        }
        defer { _ = signals }
        RunLoop.main.run()
    default:
        complain("usage: streamwatch-sensors devices | check <profile> | look <profile> | watch <profile> <database>")
        exit(2)
    }
} catch {
    // What is wrong with a profile is said in full; the system's own errors read better in their short form.
    complain(error is DecodingError || error is SensorError ? "\(error)" : error.localizedDescription)
    exit(1)
}
