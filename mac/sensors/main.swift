// SPDX-License-Identifier: GPL-3.0-only
// StreamWatch Sensors: the optional program that watches a DAC's lights and listens for its relay.
// mac/install-sensors.sh builds it and runs it as a LaunchAgent.
import Foundation

func list(_ title: String, _ devices: [(name: String, uid: String)]) {
    print("\(title):")
    for device in devices { print("  \(device.name)\n    \(device.uid)") }
    if devices.isEmpty { print("  none") }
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
    case ("watch", 3):
        let watcher = Watcher(profile: try SensorProfile.load(arguments[1]), store: try Store(path: arguments[2]))
        watcher.look()
        // The timer keeps the watcher.
        _ = Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { _ in watcher.look() }
        RunLoop.main.run()
    default:
        complain("usage: streamwatch-sensors devices | check <profile> | watch <profile> <database>")
        exit(2)
    }
} catch {
    // What is wrong with a profile is said in full; the system's own errors read better in their short form.
    complain(error is DecodingError || error is SensorError ? "\(error)" : error.localizedDescription)
    exit(1)
}
