// SPDX-License-Identifier: GPL-3.0-only
// Watches one DAC: reads its lights with a camera and its relay with a microphone while it plays, and writes one row
// for each change of its rate. It reads Core Audio and never sets anything there.
import AVFoundation
import CoreAudio
import Foundation
import SQLite3

/// Seconds on the clock the readings, the clicks and the changes of rate share.
func uptime() -> TimeInterval { ProcessInfo.processInfo.systemUptime }

func complain(_ message: String) {
    FileHandle.standardError.write(Data("[sensors] \(message)\n".utf8))
}

// MARK: - Core Audio, read only

enum AudioDevice {
    static let none = AudioObjectID(kAudioObjectUnknown)

    static func address(_ selector: AudioObjectPropertySelector,
                        scope: AudioObjectPropertyScope = kAudioObjectPropertyScopeGlobal) -> AudioObjectPropertyAddress {
        AudioObjectPropertyAddress(mSelector: selector, mScope: scope, mElement: kAudioObjectPropertyElementMain)
    }

    private static func read<Value>(_ object: AudioObjectID, _ selector: AudioObjectPropertySelector, _ initial: Value) -> Value? {
        var address = address(selector)
        var value = initial
        var size = UInt32(MemoryLayout<Value>.size)
        let status = withUnsafeMutablePointer(to: &value) { AudioObjectGetPropertyData(object, &address, 0, nil, &size, $0) }
        return status == noErr ? value : nil
    }

    /// The device with this identifier, or `none` while it is not connected.
    static func withUID(_ uid: String) -> AudioObjectID {
        var address = address(kAudioHardwarePropertyTranslateUIDToDevice)
        var name = uid as CFString
        var device = none
        var size = UInt32(MemoryLayout<AudioObjectID>.size)
        let status = withUnsafeMutablePointer(to: &name) {
            AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &address,
                                       UInt32(MemoryLayout<CFString>.size), $0, &size, &device)
        }
        return status == noErr ? device : none
    }

    static func rate(_ device: AudioObjectID) -> Int? {
        read(device, kAudioDevicePropertyNominalSampleRate, Float64(0)).flatMap { $0 > 0 ? Int($0.rounded()) : nil }
    }

    /// Whether any program is playing through the device.
    static func isRunning(_ device: AudioObjectID) -> Bool {
        read(device, kAudioDevicePropertyDeviceIsRunningSomewhere, UInt32(0)).map { $0 != 0 } ?? false
    }

    static func outputs() -> [(name: String, uid: String)] {
        var address = address(kAudioHardwarePropertyDevices)
        let system = AudioObjectID(kAudioObjectSystemObject)
        var size: UInt32 = 0
        guard AudioObjectGetPropertyDataSize(system, &address, 0, nil, &size) == noErr else { return [] }
        var devices = [AudioObjectID](repeating: none, count: Int(size) / MemoryLayout<AudioObjectID>.size)
        guard AudioObjectGetPropertyData(system, &address, 0, nil, &size, &devices) == noErr else { return [] }
        return devices.compactMap { device in
            var streams = Self.address(kAudioDevicePropertyStreams, scope: kAudioObjectPropertyScopeOutput)
            var streamSize: UInt32 = 0
            guard AudioObjectGetPropertyDataSize(device, &streams, 0, nil, &streamSize) == noErr, streamSize > 0,
                  let name = read(device, kAudioObjectPropertyName, "" as CFString),
                  let uid = read(device, kAudioDevicePropertyDeviceUID, "" as CFString) else { return nil }
            return (name as String, uid as String)
        }
    }
}

// MARK: - The collector's database

/// The two statements this program may run in the collector's database. The collector makes the tables.
final class Store {
    private let queue = DispatchQueue(label: "com.streamwatch.sensors.store")
    private var database: OpaquePointer?
    private var insertCheck: OpaquePointer?
    private var insertMessage: OpaquePointer?

    init(path: String) throws {
        guard sqlite3_open_v2(path, &database, SQLITE_OPEN_READWRITE, nil) == SQLITE_OK,
              sqlite3_busy_timeout(database, 30_000) == SQLITE_OK,
              sqlite3_prepare_v2(database, """
                INSERT INTO dac_checks(ts, previous_rate_hz, rate_hz, outcome, light_rate_hz, light_confidence,
                                       light_delay_s, click_offset_s) VALUES(?,?,?,?,?,?,?,?)
                """, -1, &insertCheck, nil) == SQLITE_OK,
              sqlite3_prepare_v2(database, "INSERT INTO collector_health(ts, component, message) VALUES(?,'sensors',?)",
                                 -1, &insertMessage, nil) == SQLITE_OK else {
            throw SensorError("The collector's database cannot be used: \(String(cString: sqlite3_errmsg(database))). "
                + "Install or update the collector first, with mac/install.sh.")
        }
    }

    /// Messages carry no device's name or identifier: the research agent can read them.
    func health(_ message: String) {
        complain(message)
        run(insertMessage, [Date().timeIntervalSince1970, message])
    }

    func record(_ result: DACCheck.Result) {
        let check = result.check
        func afterChange(_ at: TimeInterval) -> Double { ((at - check.changedAt) * 1000).rounded() / 1000 }
        run(insertCheck, [
            Date().timeIntervalSince1970 - (uptime() - check.changedAt), Double(check.previousRate), Double(check.rate),
            result.outcome.rawValue, result.light.map { Double($0.rate) }, result.light?.confidence,
            result.light.map { afterChange($0.at) }, result.click.map(afterChange)
        ])
    }

    private func run(_ statement: OpaquePointer?, _ values: [Any?]) {
        queue.async { [database] in
            for (index, value) in values.enumerated() {
                let position = Int32(index + 1)
                switch value {
                case let number as Double: sqlite3_bind_double(statement, position, number)
                case let text as String:
                    sqlite3_bind_text(statement, position, text, -1, unsafeBitCast(-1, to: sqlite3_destructor_type.self))
                default: sqlite3_bind_null(statement, position)
                }
            }
            if sqlite3_step(statement) != SQLITE_DONE {
                complain("A row was not written: \(String(cString: sqlite3_errmsg(database)))")
            }
            sqlite3_reset(statement)
        }
    }
}

// MARK: - Camera and microphone

enum SensorEvent {
    case started
    case light(LightReading)
    case click(TimeInterval)
    case unavailable(String)
}

/// One camera or one microphone, on a queue of its own. It hands on readings, never a picture or a sound.
protocol SensorCapture: AnyObject {
    func start()
    func stop()
}

/// A camera or a microphone that macOS knows.
final class HardwareCapture: NSObject, SensorCapture, @unchecked Sendable {
    enum Configuration {
        case camera(SensorProfile.Camera)
        case microphone(SensorProfile.Microphone)

        var mediaType: AVMediaType {
            switch self { case .camera: .video; case .microphone: .audio }
        }

        var deviceID: String? {
            switch self { case let .camera(profile): profile.deviceID; case let .microphone(profile): profile.deviceID }
        }

        var name: String {
            switch self { case .camera: "Camera"; case .microphone: "Microphone" }
        }
    }

    private let configuration: Configuration
    private let handler: (SensorCapture, SensorEvent) -> Void
    private let queue = DispatchQueue(label: "com.streamwatch.sensors.capture", qos: .utility)
    // The session, the observers and the reader belong to the queue, sample callbacks included.
    private var session: AVCaptureSession?
    private var observers: [NSObjectProtocol] = []
    private var lights = LightReader()

    init(_ configuration: Configuration, handler: @escaping (SensorCapture, SensorEvent) -> Void) {
        self.configuration = configuration
        self.handler = handler
    }

    private func receive(_ event: SensorEvent) { handler(self, event) }

    /// The devices a profile can name. A camera has to be a connected one, not the Mac's own.
    static func devices(for mediaType: AVMediaType) -> [AVCaptureDevice] {
        AVCaptureDevice.DiscoverySession(deviceTypes: mediaType == .video ? [.external] : [.microphone],
                                         mediaType: mediaType, position: .unspecified).devices
    }

    func start() {
        queue.async { self.startCapture() }
    }

    func stop() {
        queue.async {
            self.observers.forEach(NotificationCenter.default.removeObserver)
            self.observers = []
            self.session?.stopRunning()
            self.session = nil
        }
    }

    private func startCapture() {
        guard session == nil else { return }
        guard AVCaptureDevice.authorizationStatus(for: configuration.mediaType) == .authorized else {
            return receive(.unavailable("macOS does not allow it yet. It is allowed for StreamWatch Sensors under "
                + "System Settings > Privacy & Security > \(configuration.name)"))
        }
        guard let device = Self.devices(for: configuration.mediaType).first(where: { $0.uniqueID == configuration.deviceID }) else {
            return receive(.unavailable("the one the profile names is not connected"))
        }
        let session = AVCaptureSession()
        do {
            let input = try AVCaptureDeviceInput(device: device)
            guard session.canAddInput(input) else { return receive(.unavailable("its input cannot be used")) }
            session.addInput(input)
        } catch let error as NSError {
            // The system's own text can name the device.
            return receive(.unavailable("it could not be opened (\(error.domain) \(error.code))"))
        }
        let output: AVCaptureOutput
        switch configuration {
        case .camera:
            if session.canSetSessionPreset(.vga640x480) { session.sessionPreset = .vga640x480 }
            let video = AVCaptureVideoDataOutput()
            video.alwaysDiscardsLateVideoFrames = true
            video.videoSettings = [kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA]
            video.setSampleBufferDelegate(self, queue: queue)
            output = video
        case .microphone:
            let audio = AVCaptureAudioDataOutput()
            audio.audioSettings = [AVFormatIDKey: kAudioFormatLinearPCM, AVLinearPCMBitDepthKey: 16,
                                   AVLinearPCMIsFloatKey: false, AVLinearPCMIsBigEndianKey: false,
                                   AVLinearPCMIsNonInterleaved: false]
            audio.setSampleBufferDelegate(self, queue: queue)
            output = audio
        }
        guard session.canAddOutput(output) else { return receive(.unavailable("its output cannot be set up")) }
        session.addOutput(output)
        for (name, object) in [(AVCaptureSession.runtimeErrorNotification, session as AnyObject),
                               (AVCaptureDevice.wasDisconnectedNotification, device as AnyObject)] {
            observers.append(NotificationCenter.default.addObserver(forName: name, object: object, queue: nil) { [weak self] _ in
                self?.receive(.unavailable("it stopped or was disconnected"))
            })
        }
        self.session = session
        session.startRunning()
        receive(session.isRunning ? .started : .unavailable("it did not start"))
    }

    private func readFrame(_ buffer: CMSampleBuffer, at: TimeInterval, profile: SensorProfile.Camera) {
        guard lights.wantsFrame(at: at), let pixels = CMSampleBufferGetImageBuffer(buffer),
              CVPixelBufferGetPixelFormatType(pixels) == kCVPixelFormatType_32BGRA,
              CVPixelBufferLockBaseAddress(pixels, .readOnly) == kCVReturnSuccess else { return }
        defer { CVPixelBufferUnlockBaseAddress(pixels, .readOnly) }
        guard let base = CVPixelBufferGetBaseAddress(pixels)?.assumingMemoryBound(to: UInt8.self) else { return }
        let frame = Frame(pixels: base, width: CVPixelBufferGetWidth(pixels), height: CVPixelBufferGetHeight(pixels),
                          bytesPerRow: CVPixelBufferGetBytesPerRow(pixels))
        if let reading = lights.read(frame, at: at, profile: profile) { receive(.light(reading)) }
    }

    private func readSound(_ buffer: CMSampleBuffer, at: TimeInterval, profile: SensorProfile.Microphone) {
        guard let data = CMSampleBufferGetDataBuffer(buffer),
              let format = CMSampleBufferGetFormatDescription(buffer),
              let pcm = CMAudioFormatDescriptionGetStreamBasicDescription(format)?.pointee,
              pcm.mFormatID == kAudioFormatLinearPCM, pcm.mBitsPerChannel == 16,
              pcm.mFormatFlags & (kAudioFormatFlagIsFloat | kAudioFormatFlagIsBigEndian) == 0 else { return }
        var length = 0
        var total = 0
        var pointer: UnsafeMutablePointer<Int8>?
        guard CMBlockBufferGetDataPointer(data, atOffset: 0, lengthAtOffsetOut: &length,
                                          totalLengthOut: &total, dataPointerOut: &pointer) == kCMBlockBufferNoErr,
              length == total, let pointer else { return }
        if let offset = profile.click(in: UnsafeRawBufferPointer(start: pointer, count: total),
                                      channels: Int(pcm.mChannelsPerFrame), sampleRate: pcm.mSampleRate) {
            receive(.click(at + offset))
        }
    }
}

extension HardwareCapture: AVCaptureVideoDataOutputSampleBufferDelegate, AVCaptureAudioDataOutputSampleBufferDelegate {
    func captureOutput(_ output: AVCaptureOutput, didOutput buffer: CMSampleBuffer, from connection: AVCaptureConnection) {
        let host = CMClockGetHostTimeClock()
        guard let clock = session?.synchronizationClock else { return }
        let hostTime = CMSyncConvertTime(CMSampleBufferGetPresentationTimeStamp(buffer), from: clock, to: host)
        let age = CMTimeSubtract(CMClockGetTime(host), hostTime).seconds
        guard age.isFinite, (-0.02...0.5).contains(age) else { return }
        let at = uptime() - age
        switch configuration {
        case let .camera(profile): readFrame(buffer, at: at, profile: profile)
        case let .microphone(profile): readSound(buffer, at: at, profile: profile)
        }
    }
}

// MARK: - The watch

/// Runs on the main queue.
final class Watcher {
    private final class Sensor {
        let configuration: HardwareCapture.Configuration
        var capture: SensorCapture?
        var retryAt: TimeInterval = 0
        var problem: String?

        init(_ configuration: HardwareCapture.Configuration) { self.configuration = configuration }

        /// macOS guards its own cameras and microphones. A phone's pictures come from the phone's app.
        var needsPermission: Bool {
            if case let .camera(profile) = configuration { return profile.phone == nil }
            return true
        }

        func makeCapture(_ handler: @escaping (SensorCapture, SensorEvent) -> Void) -> SensorCapture {
            if case let .camera(profile) = configuration, let phone = profile.phone {
                return PhoneCapture(profile, phone: phone, handler: handler)
            }
            return HardwareCapture(configuration, handler: handler)
        }
    }

    /// The DAC can fall silent while its rate changes, so a short silence does not end the watch.
    static let silence: TimeInterval = 10

    private let profile: SensorProfile
    private let store: Store
    private let sensors: [Sensor]
    private var device: AudioObjectID?
    private var rate: Int?
    private var lastPlayed = -TimeInterval.infinity
    private var checks: CheckKeeper

    init(profile: SensorProfile, store: Store) {
        self.profile = profile
        self.store = store
        checks = CheckKeeper(maximumLatency: profile.microphone?.maximumLatency)
        sensors = [profile.camera.map { Sensor(.camera($0)) }, profile.microphone.map { Sensor(.microphone($0)) }].compactMap { $0 }
    }

    /// Once a second: finds the DAC, follows whether it plays, and records a check whose time is up.
    func look() {
        let now = uptime()
        let found = AudioDevice.withUID(profile.deviceUID)
        if found != device { follow(found) }
        if AudioDevice.isRunning(found) { lastPlayed = now }
        if now - lastPlayed <= Self.silence {
            startSensors(now)
        } else {
            stopSensors()
        }
        checks.finished(at: now).map(store.record)
    }

    /// A DAC that was unplugged or switched off comes back as another object, with no listener on it.
    private func follow(_ found: AudioObjectID) {
        device = found
        rate = AudioDevice.rate(found)
        guard found != AudioDevice.none else { return store.health("the profile's DAC is not connected") }
        var address = AudioDevice.address(kAudioDevicePropertyNominalSampleRate)
        let status = AudioObjectAddPropertyListenerBlock(found, &address, .main) { [weak self] _, _ in
            guard let self, self.device == found, let new = AudioDevice.rate(found), new != self.rate else { return }
            if let previous = self.rate {
                let watching = self.sensors.contains { $0.capture != nil }
                self.checks.rateChanged(from: previous, to: new, at: uptime(), watching: watching).map(self.store.record)
            }
            self.rate = new
        }
        store.health(status == noErr ? "watching the profile's DAC" : "the DAC's rate cannot be followed (status \(status))")
        // Asked here, so that macOS never asks on behalf of a DAC that is not there. It asks once.
        for sensor in sensors where sensor.needsPermission && AVCaptureDevice.authorizationStatus(for: sensor.configuration.mediaType) == .notDetermined {
            AVCaptureDevice.requestAccess(for: sensor.configuration.mediaType) { _ in }
        }
    }

    private func startSensors(_ now: TimeInterval) {
        for sensor in sensors where sensor.capture == nil && now >= sensor.retryAt {
            let capture = sensor.makeCapture { [weak self, weak sensor] capture, event in
                DispatchQueue.main.async {
                    // A capture that was stopped can still have an event on its way.
                    guard let self, let sensor, sensor.capture === capture else { return }
                    self.receive(event, from: sensor)
                }
            }
            sensor.capture = capture
            capture.start()
        }
    }

    func stopSensors() {
        for sensor in sensors {
            sensor.capture?.stop()
            sensor.capture = nil
        }
    }

    private func receive(_ event: SensorEvent, from sensor: Sensor) {
        switch event {
        case .started:
            sensor.problem = nil
        case let .light(reading):
            checks.add(light: reading)
        case let .click(at):
            checks.add(click: at)
        case let .unavailable(problem):
            sensor.capture?.stop()
            sensor.capture = nil
            sensor.retryAt = uptime() + 60
            if sensor.problem != problem { store.health("\(sensor.configuration.name): \(problem)") }
            sensor.problem = problem
        }
    }
}
