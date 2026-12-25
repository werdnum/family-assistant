@testable import FamilyAssistant
import Foundation
import XCTest

final class VoiceDiagnosticRecorder: @unchecked Sendable {
    private let lock = NSLock()
    private var storage: [(String, [String: String], Bool)] = []
    var records: [(String, [String: String], Bool)] {
        lock.withLock { storage }
    }

    lazy var diagnostics = VoiceConnectionDiagnostics { [weak self] event, fields, failure in
        guard let self else { return }
        self.lock.withLock { self.storage.append((event, fields, failure)) }
    }
}

/// In-memory ``GeminiLiveSocket`` for driving the client without a network.
///
/// Project targets build with `SWIFT_VERSION = 5.0` and no default `@MainActor`
/// isolation or `NonisolatedNonsendingByDefault`, so `@MainActor` clients
/// (`GeminiLiveClient`, `LiveInteractionsWebSocketClient`) hop onto the global
/// concurrent executor when awaiting the nonisolated `GeminiLiveSocket`
/// `send(_:)` and `receive()` requirements while tests invoke `push(_:)`,
/// `finish()`, `fail(_:)`, and `close()` on `@MainActor`. All state, buffered
/// frames, and waiter handoffs are synchronized under `lock`.
final class FakeGeminiLiveSocket: GeminiLiveSocket, @unchecked Sendable {
    private struct WaiterQueue<Output> {
        private var waiters: [(id: UInt64, continuation: CheckedContinuation<Output, Error>)] = []
        private var cancelledIDs: Set<UInt64> = []

        mutating func register(id: UInt64, continuation: CheckedContinuation<Output, Error>) {
            waiters.append((id: id, continuation: continuation))
        }

        mutating func popFirst() -> CheckedContinuation<Output, Error>? {
            waiters.isEmpty ? nil : waiters.removeFirst().continuation
        }

        mutating func consumeCancellation(id: UInt64) -> Bool {
            cancelledIDs.remove(id) != nil
        }

        mutating func cancel(id: UInt64) -> CheckedContinuation<Output, Error>? {
            if let index = waiters.firstIndex(where: { $0.id == id }) {
                return waiters.remove(at: index).continuation
            }
            cancelledIDs.insert(id)
            return nil
        }

        mutating func clearCancellation(id: UInt64) {
            cancelledIDs.remove(id)
        }

        mutating func drainAll() -> [CheckedContinuation<Output, Error>] {
            let continuations = waiters.map(\.continuation)
            waiters.removeAll()
            return continuations
        }
    }

    private struct State {
        var sentFrames: [String] = []
        var didClose = false
        var buffered: [Result<Data?, Error>] = []
        var receives = WaiterQueue<Data?>()
        var sends = WaiterQueue<Void>()
        var suspendSend = false
        var onSendSuspended: (@Sendable () -> Void)?
        var onBeforeRegisterSendWaiter: (@Sendable () -> Void)?
        var onBeforeRegisterReceiveWaiter: (@Sendable () -> Void)?
        var onReceiveWaiterRegistered: (@Sendable () -> Void)?
        var nextWaiterID: UInt64 = 0
    }

    private let lock = NSLock()
    private var state = State()

    var sentFrames: [String] {
        lock.withLock { state.sentFrames }
    }

    var didClose: Bool {
        lock.withLock { state.didClose }
    }

    var suspendSend: Bool {
        get { lock.withLock { state.suspendSend } }
        set { lock.withLock { state.suspendSend = newValue } }
    }

    var onSendSuspended: (@Sendable () -> Void)? {
        get { lock.withLock { state.onSendSuspended } }
        set { lock.withLock { state.onSendSuspended = newValue } }
    }

    var onBeforeRegisterSendWaiter: (@Sendable () -> Void)? {
        get { lock.withLock { state.onBeforeRegisterSendWaiter } }
        set { lock.withLock { state.onBeforeRegisterSendWaiter = newValue } }
    }

    var onBeforeRegisterReceiveWaiter: (@Sendable () -> Void)? {
        get { lock.withLock { state.onBeforeRegisterReceiveWaiter } }
        set { lock.withLock { state.onBeforeRegisterReceiveWaiter = newValue } }
    }

    var onReceiveWaiterRegistered: (@Sendable () -> Void)? {
        get { lock.withLock { state.onReceiveWaiterRegistered } }
        set { lock.withLock { state.onReceiveWaiterRegistered = newValue } }
    }

    func send(_ text: String) async throws {
        enum SendAction {
            case failClosed
            case returnImmediately
            case suspend(id: UInt64, beforeRegister: (@Sendable () -> Void)?)
        }

        let action: SendAction = lock.withLock {
            if state.didClose || Task.isCancelled {
                return .failClosed
            }
            state.sentFrames.append(text)
            guard state.suspendSend else {
                return .returnImmediately
            }
            state.nextWaiterID &+= 1
            return .suspend(id: state.nextWaiterID, beforeRegister: state.onBeforeRegisterSendWaiter)
        }

        switch action {
        case .failClosed:
            throw CancellationError()
        case .returnImmediately:
            return
        case let .suspend(id, beforeRegister):
            defer {
                lock.withLock { state.sends.clearCancellation(id: id) }
            }
            try await withTaskCancellationHandler {
                try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
                    beforeRegister?()
                    enum RegistrationOutcome {
                        case cancelImmediately
                        case suspended((@Sendable () -> Void)?)
                    }
                    let outcome: RegistrationOutcome = lock.withLock {
                        if state.didClose || state.sends.consumeCancellation(id: id) || Task.isCancelled {
                            return .cancelImmediately
                        }
                        state.sends.register(id: id, continuation: continuation)
                        return .suspended(state.onSendSuspended)
                    }
                    switch outcome {
                    case .cancelImmediately:
                        continuation.resume(throwing: CancellationError())
                    case let .suspended(onSuspended):
                        onSuspended?()
                    }
                }
            } onCancel: {
                let continuation = lock.withLock { state.sends.cancel(id: id) }
                continuation?.resume(throwing: CancellationError())
            }
        }
    }

    func receive() async throws -> Data? {
        let (id, beforeRegister): (UInt64, (@Sendable () -> Void)?) = lock.withLock {
            state.nextWaiterID &+= 1
            return (state.nextWaiterID, state.onBeforeRegisterReceiveWaiter)
        }
        defer {
            lock.withLock { state.receives.clearCancellation(id: id) }
        }
        return try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Data?, Error>) in
                beforeRegister?()
                enum RegistrationOutcome {
                    case resume(Result<Data?, Error>)
                    case parked((@Sendable () -> Void)?)
                }
                let outcome: RegistrationOutcome = lock.withLock {
                    if state.didClose || state.receives.consumeCancellation(id: id) || Task.isCancelled {
                        return .resume(.failure(CancellationError()))
                    }
                    if !state.buffered.isEmpty {
                        return .resume(state.buffered.removeFirst())
                    }
                    state.receives.register(id: id, continuation: continuation)
                    return .parked(state.onReceiveWaiterRegistered)
                }
                switch outcome {
                case let .resume(result):
                    continuation.resume(with: result)
                case let .parked(onRegistered):
                    onRegistered?()
                }
            }
        } onCancel: {
            let continuation = lock.withLock { state.receives.cancel(id: id) }
            continuation?.resume(throwing: CancellationError())
        }
    }

    func close() {
        let (receiveContinuations, sendContinuations) = lock.withLock {
            state.didClose = true
            state.buffered.removeAll()
            return (state.receives.drainAll(), state.sends.drainAll())
        }
        for continuation in receiveContinuations {
            continuation.resume(throwing: CancellationError())
        }
        for continuation in sendContinuations {
            continuation.resume(throwing: CancellationError())
        }
    }

    /// Deliver one inbound frame to the client's receive loop.
    func push(_ json: String) {
        deliver(.success(Data(json.utf8)))
    }

    func finish() {
        deliver(.success(nil))
    }

    /// Fail the pending receive, simulating a dropped connection.
    func fail(_ error: Error) {
        deliver(.failure(error))
    }

    private func deliver(_ result: Result<Data?, Error>) {
        let continuation: CheckedContinuation<Data?, Error>? = lock.withLock {
            if state.didClose {
                return nil
            }
            if let waiter = state.receives.popFirst() {
                return waiter
            }
            state.buffered.append(result)
            return nil
        }
        continuation?.resume(with: result)
    }
}

@MainActor
final class GeminiLiveClientTests: XCTestCase {
    func testConnectionDiagnosticsExcludeTokenAndSetupContent() async throws {
        let recorder = VoiceDiagnosticRecorder()
        let socket = FakeGeminiLiveSocket()
        let client = GeminiLiveClient(diagnostics: recorder.diagnostics, socketFactory: { _ in socket })
        try await client.connect(
            token: makeToken(token: "auth_tokens/private-secret", apiVersion: "v1beta"),
            activityDetection: VoiceActivityDetectionConfig()
        )
        XCTAssertEqual(recorder.records.map { $0.0 }, ["socket_start", "setup_sent"])
        let fields = try XCTUnwrap(recorder.records.first?.1)
        XCTAssertEqual(fields["api_version"], "v1beta")
        XCTAssertGreaterThan(Int(fields["setup_bytes"] ?? "0") ?? 0, 0)
        XCTAssertFalse(String(describing: recorder.records).contains("private-secret"))
        XCTAssertNil(fields["system_instruction"])
        client.close()
    }

    func testConnectFallsBackToV1AlphaWhenServerOmitsAPIVersion() async throws {
        let recorder = VoiceDiagnosticRecorder()
        let socket = FakeGeminiLiveSocket()
        var connectedURL: URL?
        let client = GeminiLiveClient(diagnostics: recorder.diagnostics, socketFactory: { url in
            connectedURL = url
            return socket
        })
        try await client.connect(
            token: makeToken(token: "auth_tokens/legacy", apiVersion: nil),
            activityDetection: VoiceActivityDetectionConfig()
        )
        XCTAssertEqual(recorder.records.first?.1["api_version"], "v1alpha")
        XCTAssertTrue(connectedURL?.path.contains(".v1alpha.") == true)
        client.close()
    }

    func testDiagnosticErrorsOnlyIncludeStructuredCodes() throws {
        let recorder = VoiceDiagnosticRecorder()
        let underlying = NSError(domain: NSPOSIXErrorDomain, code: 57,
                                 userInfo: [NSLocalizedDescriptionKey: "private transcript"])
        let error = try NSError(domain: NSURLErrorDomain, code: -1005, userInfo: [
            NSUnderlyingErrorKey: underlying,
            NSURLErrorFailingURLErrorKey: XCTUnwrap(URL(string: "https://example.com/?access_token=secret")),
            NSLocalizedDescriptionKey: "private setup",
        ])
        recorder.diagnostics.record("failed", error: error)
        let record = try XCTUnwrap(recorder.records.first)
        XCTAssertTrue(record.2)
        XCTAssertEqual(record.1["error_domain"], NSURLErrorDomain)
        XCTAssertEqual(record.1["error_code"], "-1005")
        XCTAssertEqual(record.1["underlying_1_code"], "57")
        XCTAssertFalse(String(describing: record).contains("private"))
        XCTAssertFalse(String(describing: record).contains("secret"))
    }

    func testCloseReasonIsClassifiedWithoutUploadingArbitraryText() {
        let fields = VoiceConnectionDiagnostics.closeFields(code: 1008, reason: Data(
            "Too many function declarations; maximum 128. private-tool auth_tokens/secret".utf8
        ))
        XCTAssertEqual(fields["close_code"], "1008")
        XCTAssertEqual(fields["close_reason_category"], "function_limit")
        XCTAssertFalse(String(describing: fields).contains("secret"))
        XCTAssertFalse(String(describing: fields).contains("private-tool"))
        XCTAssertEqual(VoiceConnectionDiagnostics.closeFields(code: 1008, reason: Data("private transcript".utf8))["close_reason_category"], "unclassified")
    }

    private func makeToken(token: String = "auth_tokens/abc", apiVersion: String? = "v1beta") -> EphemeralToken {
        EphemeralToken(
            token: token,
            expiresAt: nil,
            model: "gemini-test",
            systemInstruction: "sys",
            tools: [],
            config: VoiceLiveConfig(
                voiceName: "Puck",
                maxSessionMinutes: 15,
                inputTranscriptionEnabled: true,
                outputTranscriptionEnabled: true
            ),
            apiVersion: apiVersion
        )
    }

    /// Collects events from the client's stream on a background task.
    private final class EventCollector {
        private(set) var events: [GeminiLiveServerEvent] = []
        private(set) var finished = false
        private var task: Task<Void, Never>?

        func start(_ client: GeminiLiveClient) {
            task = Task { @MainActor in
                for await event in client.events {
                    self.events.append(event)
                }
                self.finished = true
            }
        }

        func stop() {
            task?.cancel()
        }
    }

    private func waitUntil(
        timeout: TimeInterval = 2,
        _ condition: @MainActor () -> Bool
    ) async throws {
        let deadline = Date().addingTimeInterval(timeout)
        while !condition() {
            if Date() > deadline {
                XCTFail("Condition not met before timeout.")
                return
            }
            try await Task.sleep(nanoseconds: 1_000_000)
        }
    }

    // MARK: - Endpoint construction

    func testEphemeralTokenUsesConstrainedEndpointAndAccessTokenParam() throws {
        let url = try GeminiLiveClient.endpointURL(token: "auth_tokens/abc", host: "example.test")
        XCTAssertEqual(url.scheme, "wss")
        XCTAssertEqual(url.host, "example.test")
        XCTAssertTrue(url.path.contains(".v1beta."))
        XCTAssertTrue(url.path.hasSuffix("GenerativeService.BidiGenerateContentConstrained"))
        let components = try XCTUnwrap(URLComponents(url: url, resolvingAgainstBaseURL: false))
        XCTAssertEqual(components.queryItems?.first?.name, "access_token")
        XCTAssertEqual(components.queryItems?.first?.value, "auth_tokens/abc")
    }

    func testRawKeyUsesUnconstrainedEndpointAndKeyParam() throws {
        let url = try GeminiLiveClient.endpointURL(token: "rawkey", host: "example.test")
        XCTAssertTrue(url.path.hasSuffix("GenerativeService.BidiGenerateContent"))
        let components = try XCTUnwrap(URLComponents(url: url, resolvingAgainstBaseURL: false))
        XCTAssertEqual(components.queryItems?.first?.name, "key")
        XCTAssertEqual(components.queryItems?.first?.value, "rawkey")
    }

    // MARK: - Lifecycle

    func testCloseCancelsSocketWhileSetupIsStillSending() async throws {
        let socket = FakeGeminiLiveSocket()
        socket.suspendSend = true
        let suspended = expectation(description: "Setup send is suspended")
        socket.onSendSuspended = { suspended.fulfill() }
        let client = GeminiLiveClient(socketFactory: { _ in socket })
        let connection = Task { try await client.connect(token: makeToken(), activityDetection: VoiceActivityDetectionConfig()) }
        await fulfillment(of: [suspended], timeout: 2)

        client.close()

        XCTAssertTrue(socket.didClose)
        do {
            try await connection.value
            XCTFail("Closing during setup should cancel the pending send")
        } catch is CancellationError {
            // Closing the owned socket unblocks its pending write.
        }
    }

    func testConnectSendsSetupFrame() async throws {
        let socket = FakeGeminiLiveSocket()
        let client = GeminiLiveClient(host: "h", socketFactory: { _ in socket })
        try await client.connect(token: makeToken(), activityDetection: VoiceActivityDetectionConfig())
        XCTAssertEqual(socket.sentFrames.count, 1)
        XCTAssertTrue(socket.sentFrames[0].contains("\"setup\""))
        client.close()
    }

    func testReceiveLoopYieldsDecodedEvents() async throws {
        let socket = FakeGeminiLiveSocket()
        let client = GeminiLiveClient(host: "h", socketFactory: { _ in socket })
        let collector = EventCollector()
        collector.start(client)

        try await client.connect(token: makeToken(), activityDetection: VoiceActivityDetectionConfig())
        socket.push(#"{"setupComplete":{}}"#)
        socket.push(#"{"serverContent":{"outputTranscription":{"text":"hi"},"turnComplete":true}}"#)

        try await waitUntil { collector.events.contains(.turnComplete(reason: nil, waitingForInput: false, interactionStatus: nil)) }
        XCTAssertEqual(collector.events, [.setupComplete, .outputTranscription("hi"), .turnComplete(reason: nil, waitingForInput: false, interactionStatus: nil)])

        client.close()
        collector.stop()
    }

    func testSendAudioEmitsRealtimeFrame() async throws {
        let socket = FakeGeminiLiveSocket()
        let client = GeminiLiveClient(host: "h", socketFactory: { _ in socket })
        try await client.connect(token: makeToken(), activityDetection: VoiceActivityDetectionConfig())
        try await client.sendAudio(Data([0x01, 0x02]))
        XCTAssertTrue(socket.sentFrames.last?.contains("\"realtimeInput\"") == true)
        XCTAssertTrue(socket.sentFrames.last?.contains("\"audio\"") == true)
        XCTAssertFalse(socket.sentFrames.last?.contains("\"mediaChunks\"") == true)
        client.close()
    }

    func testSendToolResponsesEmitsToolResponseFrame() async throws {
        let socket = FakeGeminiLiveSocket()
        let client = GeminiLiveClient(host: "h", socketFactory: { _ in socket })
        try await client.connect(token: makeToken(), activityDetection: VoiceActivityDetectionConfig())
        try await client.sendToolResponses([
            GeminiFunctionResponse(id: "c1", name: "noop", response: .object([:])),
        ])
        XCTAssertTrue(socket.sentFrames.last?.contains("\"toolResponse\"") == true)
        client.close()
    }

    func testSendAudioBeforeConnectThrows() async throws {
        let client = GeminiLiveClient(host: "h", socketFactory: { _ in FakeGeminiLiveSocket() })
        do {
            try await client.sendAudio(Data([0x00]))
            XCTFail("Expected notConnected error.")
        } catch {
            XCTAssertEqual(error as? GeminiLiveError, .notConnected)
        }
    }

    func testCleanSocketEndFinishesStreamWithoutError() async throws {
        let socket = FakeGeminiLiveSocket()
        let client = GeminiLiveClient(socketFactory: { _ in socket })
        let collector = EventCollector()
        collector.start(client)
        socket.finish()

        try await client.connect(token: makeToken(), activityDetection: VoiceActivityDetectionConfig())
        try await waitUntil { collector.finished }

        XCTAssertNil(client.lastError)
        XCTAssertTrue(socket.didClose)
    }

    func testSocketFailureFinishesStreamAndRecordsError() async throws {
        struct DropError: Error {}
        let socket = FakeGeminiLiveSocket()
        let client = GeminiLiveClient(host: "h", socketFactory: { _ in socket })
        let collector = EventCollector()
        collector.start(client)

        try await client.connect(token: makeToken(), activityDetection: VoiceActivityDetectionConfig())
        socket.fail(DropError())

        try await waitUntil { client.lastError != nil }
        XCTAssertTrue(client.lastError is DropError)
        collector.stop()
    }

    func testMalformedFrameFinishesStreamWithError() async throws {
        let socket = FakeGeminiLiveSocket()
        let client = GeminiLiveClient(host: "h", socketFactory: { _ in socket })
        let collector = EventCollector()
        collector.start(client)

        try await client.connect(token: makeToken(), activityDetection: VoiceActivityDetectionConfig())
        socket.push("this is not valid json {")

        try await waitUntil { client.lastError != nil }
        collector.stop()
    }

    func testCloseIsIdempotent() async throws {
        let socket = FakeGeminiLiveSocket()
        let client = GeminiLiveClient(host: "h", socketFactory: { _ in socket })
        try await client.connect(token: makeToken(), activityDetection: VoiceActivityDetectionConfig())
        client.close()
        client.close()
        XCTAssertTrue(socket.didClose)
        XCTAssertNil(client.lastError)
    }

    // MARK: - FakeGeminiLiveSocket concurrency determinism

    private final class LockedValue<Value>: @unchecked Sendable {
        private let lock = NSLock()
        private var value: Value

        init(_ initialValue: Value) {
            value = initialValue
        }

        func withValue<Result>(_ body: (inout Value) -> Result) -> Result {
            lock.withLock { body(&value) }
        }
    }

    func testFrameDeliveredDuringReceiveWaiterRegistrationIsNotLostAndPreservesOrder() async throws {
        let socket = FakeGeminiLiveSocket()
        let injected = LockedValue(false)
        let parkedCount = LockedValue(0)

        let firstCompleted = expectation(description: "First receive returns frame injected before registration")
        let parked = expectation(description: "Third receive parked its waiter")
        let thirdCompleted = expectation(description: "Third receive resumes with subsequent frame")

        socket.onBeforeRegisterReceiveWaiter = {
            let shouldInject = injected.withValue { flag -> Bool in
                guard !flag else { return false }
                flag = true
                return true
            }
            guard shouldInject else { return }
            DispatchQueue.global(qos: .userInitiated).sync {
                socket.push(#"{"setupComplete":{}}"#)
                socket.push(#"{"serverContent":{"turnComplete":true}}"#)
            }
        }
        socket.onReceiveWaiterRegistered = {
            parkedCount.withValue { $0 += 1 }
            parked.fulfill()
        }

        let firstTask = Task {
            defer { firstCompleted.fulfill() }
            return try await socket.receive()
        }
        await fulfillment(of: [firstCompleted], timeout: 2)
        let firstRaw = try await firstTask.value
        let firstData = try XCTUnwrap(firstRaw)
        XCTAssertEqual(String(decoding: firstData, as: UTF8.self), #"{"setupComplete":{}}"#)

        let secondRaw = try await socket.receive()
        let secondData = try XCTUnwrap(secondRaw)
        XCTAssertEqual(String(decoding: secondData, as: UTF8.self), #"{"serverContent":{"turnComplete":true}}"#)
        XCTAssertEqual(parkedCount.withValue { $0 }, 0)

        let thirdTask = Task {
            defer { thirdCompleted.fulfill() }
            return try await socket.receive()
        }
        await fulfillment(of: [parked], timeout: 2)
        socket.push(#"{"goAway":{}}"#)
        await fulfillment(of: [thirdCompleted], timeout: 2)
        let thirdRaw = try await thirdTask.value
        let thirdData = try XCTUnwrap(thirdRaw)
        XCTAssertEqual(String(decoding: thirdData, as: UTF8.self), #"{"goAway":{}}"#)

        socket.finish()
        let endData = try await socket.receive()
        XCTAssertNil(endData)
    }

    func testCancelledSendFinishesWaiterOnceAndDoesNotHang() async throws {
        // Case 1: Task cancelled right before waiter registration.
        let registrationSocket = FakeGeminiLiveSocket()
        registrationSocket.suspendSend = true
        let suspendedUnexpectedly = LockedValue(false)
        registrationSocket.onSendSuspended = { suspendedUnexpectedly.withValue { $0 = true } }
        registrationSocket.onBeforeRegisterSendWaiter = {
            withUnsafeCurrentTask { $0?.cancel() }
        }

        let regFinished = expectation(description: "Pre-registration cancelled send finished")
        let regTask = Task {
            defer { regFinished.fulfill() }
            try await registrationSocket.send("setup")
        }
        await fulfillment(of: [regFinished], timeout: 2)
        XCTAssertFalse(suspendedUnexpectedly.withValue { $0 })
        do {
            try await regTask.value
            XCTFail("Expected CancellationError")
        } catch is CancellationError {}

        // Case 2: Multiple suspended sends; one cancelled individually, remaining torn down by close().
        let socket = FakeGeminiLiveSocket()
        socket.suspendSend = true
        let bothSuspended = expectation(description: "Both sends suspended")
        bothSuspended.expectedFulfillmentCount = 2
        socket.onSendSuspended = { bothSuspended.fulfill() }

        let firstFinished = expectation(description: "First send finished on cancel")
        let secondFinished = expectation(description: "Second send finished on close")
        let firstSend = Task {
            defer { firstFinished.fulfill() }
            try await socket.send("first")
        }
        let secondSend = Task {
            defer { secondFinished.fulfill() }
            try await socket.send("second")
        }
        await fulfillment(of: [bothSuspended], timeout: 2)

        firstSend.cancel()
        await fulfillment(of: [firstFinished], timeout: 2)
        XCTAssertFalse(socket.didClose)
        do {
            try await firstSend.value
            XCTFail("Expected CancellationError for cancelled send")
        } catch is CancellationError {}

        socket.close()
        await fulfillment(of: [secondFinished], timeout: 2)
        XCTAssertTrue(socket.didClose)
        do {
            try await secondSend.value
            XCTFail("Expected CancellationError when socket closes")
        } catch is CancellationError {}

        // Case 3: Concurrent cancel() vs close() race never double-resumes or hangs.
        for iteration in 0 ..< 50 {
            let raceSocket = FakeGeminiLiveSocket()
            raceSocket.suspendSend = true
            let suspended = expectation(description: "Send suspended \(iteration)")
            let finished = expectation(description: "Send finished \(iteration)")
            raceSocket.onSendSuspended = { suspended.fulfill() }

            let sendTask = Task {
                defer { finished.fulfill() }
                try await raceSocket.send("frame-\(iteration)")
            }
            await fulfillment(of: [suspended], timeout: 2)

            let raceActionsDone = expectation(description: "Cancel and close dispatched \(iteration)")
            raceActionsDone.expectedFulfillmentCount = 2
            DispatchQueue.global(qos: .userInitiated).async {
                sendTask.cancel()
                raceActionsDone.fulfill()
            }
            DispatchQueue.global(qos: .userInitiated).async {
                raceSocket.close()
                raceActionsDone.fulfill()
            }

            await fulfillment(of: [finished, raceActionsDone], timeout: 2)
            do {
                try await sendTask.value
                XCTFail("Expected CancellationError")
            } catch is CancellationError {}
        }
    }

    func testCancelledReceiveWaiterTeardownDoesNotDropSubsequentFrames() async throws {
        // Case 1: Cancelled during waiter registration.
        let regSocket = FakeGeminiLiveSocket()
        let cancelledOnce = LockedValue(false)
        regSocket.onBeforeRegisterReceiveWaiter = {
            let shouldCancel = cancelledOnce.withValue { flag -> Bool in
                guard !flag else { return false }
                flag = true
                return true
            }
            if shouldCancel {
                withUnsafeCurrentTask { $0?.cancel() }
            }
        }
        let regCancelled = expectation(description: "Receive cancelled during registration")
        let regReceive = Task {
            defer { regCancelled.fulfill() }
            return try await regSocket.receive()
        }
        await fulfillment(of: [regCancelled], timeout: 2)
        do {
            _ = try await regReceive.value
            XCTFail("Expected CancellationError")
        } catch is CancellationError {}

        regSocket.push(#"{"setupComplete":{}}"#)
        let recoveredRaw = try await regSocket.receive()
        let recoveredFromReg = try XCTUnwrap(recoveredRaw)
        XCTAssertEqual(String(decoding: recoveredFromReg, as: UTF8.self), #"{"setupComplete":{}}"#)

        // Case 2: Cancelled while parked as a waiter, then subsequent push still delivers.
        let socket = FakeGeminiLiveSocket()
        let parked = expectation(description: "Receive parked")
        socket.onReceiveWaiterRegistered = { parked.fulfill() }
        let parkedCancelled = expectation(description: "Parked receive cancelled")
        let parkedReceive = Task {
            defer { parkedCancelled.fulfill() }
            return try await socket.receive()
        }
        await fulfillment(of: [parked], timeout: 2)

        parkedReceive.cancel()
        await fulfillment(of: [parkedCancelled], timeout: 2)
        do {
            _ = try await parkedReceive.value
            XCTFail("Expected CancellationError")
        } catch is CancellationError {}

        socket.onReceiveWaiterRegistered = nil
        socket.push(#"{"goAway":{}}"#)
        let nextRaw = try await socket.receive()
        let nextFrame = try XCTUnwrap(nextRaw)
        XCTAssertEqual(String(decoding: nextFrame, as: UTF8.self), #"{"goAway":{}}"#)

        // Case 3: close() tears down multiple receive and send waiters once and rejects later calls.
        let multiSocket = FakeGeminiLiveSocket()
        multiSocket.suspendSend = true
        let allWaitersParked = expectation(description: "Two receives and two sends parked")
        allWaitersParked.expectedFulfillmentCount = 4
        multiSocket.onReceiveWaiterRegistered = { allWaitersParked.fulfill() }
        multiSocket.onSendSuspended = { allWaitersParked.fulfill() }

        let allWaitersFinished = expectation(description: "All four waiters finished on close")
        allWaitersFinished.expectedFulfillmentCount = 4
        let r1 = Task {
            defer { allWaitersFinished.fulfill() }
            return try await multiSocket.receive()
        }
        let r2 = Task {
            defer { allWaitersFinished.fulfill() }
            return try await multiSocket.receive()
        }
        let s1 = Task {
            defer { allWaitersFinished.fulfill() }
            try await multiSocket.send("s1")
        }
        let s2 = Task {
            defer { allWaitersFinished.fulfill() }
            try await multiSocket.send("s2")
        }
        await fulfillment(of: [allWaitersParked], timeout: 2)

        multiSocket.close()
        multiSocket.close()
        await fulfillment(of: [allWaitersFinished], timeout: 2)

        for receiveTask in [r1, r2] {
            do {
                _ = try await receiveTask.value
                XCTFail("Expected CancellationError")
            } catch is CancellationError {}
        }
        for sendTask in [s1, s2] {
            do {
                try await sendTask.value
                XCTFail("Expected CancellationError")
            } catch is CancellationError {}
        }

        do {
            try await multiSocket.send("after-close")
            XCTFail("Expected CancellationError after close")
        } catch is CancellationError {}
        do {
            _ = try await multiSocket.receive()
            XCTFail("Expected CancellationError after close")
        } catch is CancellationError {}
    }

    func testConcurrentFrameDeliveryAndClientReceiveLoopPreservesOrder() async throws {
        let socket = FakeGeminiLiveSocket()
        let client = GeminiLiveClient(host: "h", socketFactory: { _ in socket })
        let totalMessages = 50
        let streamDone = expectation(description: "Client received ordered stream and finished")
        var observed: [GeminiLiveServerEvent] = []

        let consumer = Task { @MainActor in
            for await event in client.events {
                observed.append(event)
            }
            streamDone.fulfill()
        }

        try await client.connect(token: makeToken(), activityDetection: VoiceActivityDetectionConfig())

        DispatchQueue.global(qos: .userInitiated).async {
            for index in 0 ..< totalMessages {
                socket.push(#"{"serverContent":{"outputTranscription":{"text":"msg-\#(index)"}}}"#)
            }
            socket.push(#"{"serverContent":{"turnComplete":true}}"#)
            socket.finish()
        }

        await fulfillment(of: [streamDone], timeout: 5)
        await consumer.value

        let expected = (0 ..< totalMessages).map { GeminiLiveServerEvent.outputTranscription("msg-\($0)") }
            + [.turnComplete(reason: nil, waitingForInput: false, interactionStatus: nil)]
        XCTAssertEqual(observed, expected)
        XCTAssertNil(client.lastError)
        XCTAssertTrue(socket.didClose)
    }
}
