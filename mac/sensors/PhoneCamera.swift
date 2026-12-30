// SPDX-License-Identifier: GPL-3.0-only
// A phone as the camera: an app on it serves its pictures (MJPEG), and Android's adb brings them over the USB cable.
// Nothing is asked of the network, and no picture is kept.
import CoreGraphics
import Foundation
import ImageIO
import Network

final class PhoneCapture: SensorCapture, @unchecked Sendable {
    /// A stream that has stopped without closing its connection.
    static let stalled: TimeInterval = 5

    private let profile: SensorProfile.Camera
    private let phone: SensorProfile.Phone
    private let handler: (SensorCapture, SensorEvent) -> Void
    private let onFrame: ((Frame, TimeInterval) -> Void)?
    private let queue = DispatchQueue(label: "com.streamwatch.sensors.phone", qos: .utility)
    // All of these belong to the queue.
    private var connection: NWConnection?
    private var port: Int?
    private var pictures = PictureStream()
    private var lights = LightReader()
    private var lastPicture: TimeInterval = 0
    private var watchdog: DispatchSourceTimer?
    private var started = false

    init(_ profile: SensorProfile.Camera, phone: SensorProfile.Phone, handler: @escaping (SensorCapture, SensorEvent) -> Void,
         onFrame: ((Frame, TimeInterval) -> Void)? = nil) {
        self.onFrame = onFrame
        self.profile = profile
        self.phone = phone
        self.handler = handler
    }

    func start() { queue.async { self.connect() } }

    func stop() {
        queue.async {
            self.close()
            if let port = self.port { _ = self.adb(["forward", "--remove", "tcp:\(port)"]) }
            self.port = nil
        }
    }

    private func close() {
        watchdog?.cancel()
        watchdog = nil
        connection?.cancel()
        connection = nil
    }

    private func fail(_ problem: String) {
        guard connection != nil || !started else { return }
        close()
        started = true
        handler(self, .unavailable(problem))
    }

    private func connect() {
        guard connection == nil else { return }
        // `-d` is the one device on USB. adb picks a free port of this Mac's own and prints it.
        guard let answer = adb(["-d", "forward", "tcp:0", "tcp:\(phone.port)"]), let port = Int(answer), (1...65_535).contains(port) else {
            return fail("adb does not reach one phone over USB, with USB debugging allowed")
        }
        self.port = port
        let connection = NWConnection(host: "127.0.0.1", port: NWEndpoint.Port(rawValue: UInt16(port))!, using: .tcp)
        self.connection = connection
        connection.stateUpdateHandler = { [weak self, weak connection] state in
            guard let self, let connection, self.connection === connection else { return }
            if case .failed = state { self.fail("the phone's stream cannot be reached") }
        }
        connection.start(queue: queue)
        // HTTP/1.0, so that the answer is not cut into chunks.
        let request = "GET \(phone.path) HTTP/1.0\r\nHost: 127.0.0.1\r\nAccept: multipart/x-mixed-replace\r\n\r\n"
        connection.send(content: Data(request.utf8), completion: .contentProcessed { _ in })
        receive(connection)

        lastPicture = uptime()
        let watchdog = DispatchSource.makeTimerSource(queue: queue)
        watchdog.schedule(deadline: .now() + 1, repeating: 1)
        watchdog.setEventHandler { [weak self] in
            guard let self, uptime() - self.lastPicture > Self.stalled else { return }
            self.fail("no picture has come from the phone for \(Int(Self.stalled)) seconds: is its camera app streaming?")
        }
        watchdog.resume()
        self.watchdog = watchdog
    }

    private func receive(_ connection: NWConnection) {
        connection.receive(minimumIncompleteLength: 1, maximumLength: 1 << 17) { [weak self] data, _, ended, error in
            guard let self, self.connection === connection else { return }
            let at = uptime()
            do {
                // Of several pictures that came together only the last is still what the DAC shows.
                if let data, let picture = try self.pictures.add(data).last { self.read(picture, at: at) }
            } catch {
                return self.fail("\(error)")
            }
            if ended || error != nil { return self.fail("the phone ended its stream") }
            self.receive(connection)
        }
    }

    private func read(_ picture: Data, at: TimeInterval) {
        lastPicture = at
        if !started {
            started = true
            handler(self, .started)
        }
        guard lights.wantsFrame(at: at) else { return }
        let reading = Self.withFrame(of: picture) { frame in
            defer { onFrame?(frame, at) }
            return lights.read(frame, at: at, profile: profile)
        } ?? nil
        if let reading { handler(self, .light(reading)) }
    }

    /// Unpacks one JPEG into the form the rule reads.
    static func withFrame<Result>(of picture: Data, _ body: (Frame) -> Result) -> Result? {
        guard let source = CGImageSourceCreateWithData(picture as CFData, nil),
              let image = CGImageSourceCreateImageAtIndex(source, 0, nil),
              (1...4096).contains(image.width), (1...4096).contains(image.height),
              let context = CGContext(data: nil, width: image.width, height: image.height, bitsPerComponent: 8, bytesPerRow: 0,
                                      space: CGColorSpace(name: CGColorSpace.sRGB)!,
                                      bitmapInfo: CGImageAlphaInfo.noneSkipFirst.rawValue | CGBitmapInfo.byteOrder32Little.rawValue)
        else { return nil }
        context.draw(image, in: CGRect(x: 0, y: 0, width: image.width, height: image.height))
        guard let pixels = context.data?.assumingMemoryBound(to: UInt8.self) else { return nil }
        return withExtendedLifetime(context) {
            body(Frame(pixels: pixels, width: image.width, height: image.height, bytesPerRow: context.bytesPerRow))
        }
    }

    /// What adb printed, or nil when it failed or took longer than ten seconds.
    private func adb(_ arguments: [String]) -> String? {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: phone.adb)
        process.arguments = arguments
        let output = Pipe()
        process.standardOutput = output
        process.standardError = FileHandle.nullDevice
        process.standardInput = FileHandle.nullDevice
        let done = DispatchSemaphore(value: 0)
        process.terminationHandler = { _ in done.signal() }
        guard (try? process.run()) != nil else { return nil }
        guard done.wait(timeout: .now() + 10) == .success else {
            process.terminate()
            return nil
        }
        // Not to the end of the pipe: a server that adb had to start can hold it open.
        guard process.terminationStatus == 0 else { return nil }
        let bytes = arguments.contains("--remove") ? Data() : output.fileHandleForReading.availableData
        return String(decoding: bytes, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
    }
}
