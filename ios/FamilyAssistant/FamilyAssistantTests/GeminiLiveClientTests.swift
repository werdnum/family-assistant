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
    private struct State {
        var sentFrames: [String] = []
        var didClose = false
        var buffered: [Result<Data?, Error>] = []
        var waiter: CheckedContinuation<Data?, Error>?
        var suspendSend = false
        var onSendSuspended: (@Sendable () -> Void)?
        var sendWaiter: CheckedContinuation<Void, Error>?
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

    func send(_ text: String) async throws {
        let shouldSuspend: Bool? = lock.withLock {
            if state.didClose || Task.isCancelled {
                return nil
            }
            state.sentFrames.append(text)
            return state.suspendSend
        }
        guard let shouldSuspend else { throw CancellationError() }
        guard shouldSuspend else { return }

        try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
                let onSuspended: (@Sendable () -> Void)? = lock.withLock {
                    if state.didClose || Task.isCancelled {
                        return nil
                    }
                    state.sendWaiter = continuation
                    return state.onSendSuspended ?? {}
                }
                if let onSuspended {
                    onSuspended()
                } else {
                    continuation.resume(throwing: CancellationError())
                }
            }
        } onCancel: {
            let continuation = lock.withLock {
                let waiter = state.sendWaiter
                state.sendWaiter = nil
                return waiter
            }
            continuation?.resume(throwing: CancellationError())
        }
    }

    func receive() async throws -> Data? {
        try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Data?, Error>) in
                let immediate: Result<Data?, Error>? = lock.withLock {
                    if state.didClose || Task.isCancelled {
                        return .failure(CancellationError())
                    }
                    if !state.buffered.isEmpty {
                        return state.buffered.removeFirst()
                    }
                    state.waiter = continuation
                    return nil
                }
                if let immediate {
                    continuation.resume(with: immediate)
                }
            }
        } onCancel: {
            let continuation = lock.withLock {
                let waiter = state.waiter
                state.waiter = nil
                return waiter
            }
            continuation?.resume(throwing: CancellationError())
        }
    }

    func close() {
        let (waiter, sendWaiter) = lock.withLock {
            state.didClose = true
            state.buffered.removeAll()
            let receiveWaiter = state.waiter
            state.waiter = nil
            let pendingSend = state.sendWaiter
            state.sendWaiter = nil
            return (receiveWaiter, pendingSend)
        }
        sendWaiter?.resume(throwing: CancellationError())
        waiter?.resume(throwing: CancellationError())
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
            if let waiter = state.waiter {
                state.waiter = nil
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

    // MARK: - Concurrency regressions

    func testCancelledSendUnblocksWaiterOnce() async throws {
        let socket = FakeGeminiLiveSocket()
        socket.suspendSend = true
        let suspended = expectation(description: "Send is suspended")
        socket.onSendSuspended = { suspended.fulfill() }

        let sendTask = Task { try await socket.send("setup") }
        await fulfillment(of: [suspended], timeout: 2)

        sendTask.cancel()
        do {
            try await sendTask.value
            XCTFail("Expected CancellationError")
        } catch is CancellationError {}
        XCTAssertFalse(socket.didClose)
    }

    func testCancelledReceiveAndCloseFinishCleanlyWithoutDroppingFrames() async throws {
        let socket = FakeGeminiLiveSocket()
        let receiveTask = Task { try await socket.receive() }
        receiveTask.cancel()
        do {
            _ = try await receiveTask.value
            XCTFail("Expected CancellationError")
        } catch is CancellationError {}

        socket.push(#"{"setupComplete":{}}"#)
        let raw = try await socket.receive()
        let data = try XCTUnwrap(raw)
        XCTAssertEqual(String(decoding: data, as: UTF8.self), #"{"setupComplete":{}}"#)

        let closedReceive = Task { try await socket.receive() }
        socket.close()
        do {
            _ = try await closedReceive.value
            XCTFail("Expected CancellationError on close")
        } catch is CancellationError {}
        do {
            try await socket.send("after-close")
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
